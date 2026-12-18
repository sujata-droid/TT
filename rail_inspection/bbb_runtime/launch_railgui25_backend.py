#!/usr/bin/env python3
"""Runtime wrapper that keeps railgui25.py untouched and feeds it from shared memory."""

import argparse
import functools
import gzip
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path


RUNTIME_DIR = Path(__file__).resolve().parent
PROJECT_DIR = RUNTIME_DIR.parent
if str(RUNTIME_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DIR))
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

import railgui25 as gui_app
from backend_bridge import SharedMemoryBridge, compute_inclination_factor, format_diag

_BASE_LOAD_CFG = gui_app.load_cfg

CSV_FLUSH_ROWS = 5
# Draw live dashboard values at 5 Hz.  Sensor acquisition and CSV logging run
# independently, so reducing paint frequency does not lose sensor samples.
UI_REFRESH_MS = 200
DEFAULT_CLOUD_ROOT = "http://20.8.1.15:5173/api/survey"
# Three retries after the initial upload attempt.  The UI counts these as
# Retry 1/3, Retry 2/3, and Retry 3/3 while it displays the live countdown.
CLOUD_RETRY_DELAYS = (2, 5, 10)
CLOUD_UPLOAD_TIMEOUT_SECS = 300
GAUGE_NOMINAL_MM = 1676.0
LASER_CAL_FILE = Path(os.environ.get("RAIL_LASER_CAL_FILE", PROJECT_DIR / "laser_cal.json"))
LASER_ADC_MAX_RAW = 4095.0
LASER_CAL_TOLERANCE_PCT = 15.0
LASER_CAL_MAX_SPREAD = 200
LASER_CAL_SAMPLES = 50
LASER_CAL_SAMPLE_INTERVAL_MS = 200
LASER_DISPLAY_MIN_MM = 0.0
LASER_DISPLAY_MAX_MM = 237.4
LASER_DEFAULT_MPC = 160.0 / 4095.0  # 0.03907204 mm/count (25.59375 counts/mm)
LASER_ENDPOINT_TOLERANCE_PCT = 1.0
INCL_CAL_FILE = Path(os.environ.get(
    "RAIL_INCLINOMETER_CAL_FILE", PROJECT_DIR / "inclinometer_cal.json"
))
INCL_CAL_MAX_PKPK_MM = 1.0
INCL_CAL_SAMPLES = 100
INCL_CAL_SAMPLE_INTERVAL_S = 0.05
LOG_DIR = RUNTIME_DIR / "logs"
STATUS_FILE = LOG_DIR / "cloud_status.json"
QUEUE_FILE = LOG_DIR / "cloud_queue.json"
SURVEY_METADATA_FIELDS = [
    "Name",
    "Designation",
    "Station No",
    "Station Code",
    "Chainage",
    "Loop/Line Siding",
    "Turn-out No",
    "Curve No",
    "Level Crossing No",
    "Hectometer Post",
    "Bridge (Start)",
    "Bridge (End)",
    "Level Crossing (LC) In",
    "Level Crossing (LC) Out",
    "Kilometer Post (KM)",
    "Points & Crossing (P&C)",
    "Curve-In",
    "Curve Out",
    "OHE Mast (OHEM) Location",
    "Switch Expansion Joint (SEJ)",
]
CSV_FIELDS = [
    "Sample No",
    "Date & Time",
    *SURVEY_METADATA_FIELDS,
    "Latitude",
    "Longitude",
    "Distance",
    "Gauge",
    "Gauge Status",
    "Crosslevel",
    "Crosslevel Status",
    "Twist",
    "Twist Status",
    "Twist Start Distance (m)",
    "Twist Start Crosslevel (mm)",
    "Twist End Distance (m)",
    "Twist End Crosslevel (mm)",
    "Twist Distance (m)",
]


def _format_optional_float(value):
    if value is None:
        return ""
    number = float(value)
    if not math.isfinite(number):
        return ""
    return f"{number:.4f}"


def _station_metadata_for_row(station_values, is_first_row):
    return {
        field: str(station_values.get(field, "")) if is_first_row else ""
        for field in SURVEY_METADATA_FIELDS
    }


STATION_REF_PRIORITY = [
    ("Station No", "Station"),
    ("Station Code", "Station"),
    ("Curve No", "Curve"),
    ("Level Crossing No", "Level crossing"),
    ("Hectometer Post", "Hectometer Post"),
]


def _normalize_cloud_url(url: str) -> str:
    value = (url or "").strip()
    if not value:
        value = DEFAULT_CLOUD_ROOT
    value = value.rstrip("/")
    if value.endswith("/api/survey"):
        return value
    return value + "/api/survey"


def _cloud_root(url: str) -> str:
    api_url = _normalize_cloud_url(url)
    if api_url.endswith("/api/survey"):
        return api_url[:-11] or "/"
    return api_url


def _get_configured_cloud_url() -> str:
    env_val = os.environ.get("RAIL_CLOUD_URL", "").strip()
    if env_val and "onrender.com" not in env_val:
        return _normalize_cloud_url(env_val)
    try:
        config_path = PROJECT_DIR / "rail_config.json"
        if config_path.exists():
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                if cfg.get("cloud_url") and "onrender.com" not in cfg.get("cloud_url"):
                    return _normalize_cloud_url(cfg["cloud_url"])
    except Exception:
        pass
    return DEFAULT_CLOUD_ROOT

CLOUD_URL = _get_configured_cloud_url()
LOG_DIR.mkdir(parents=True, exist_ok=True)
_CLOUD_QUEUE_LOCK = threading.Lock()


def _read_queue() -> list:
    with _CLOUD_QUEUE_LOCK:
        if not QUEUE_FILE.exists():
            return []
        try:
            data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [str(x) for x in data if isinstance(x, str)]
        except Exception:
            pass
        return []


def _write_queue(items: list) -> None:
    with _CLOUD_QUEUE_LOCK:
        QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        QUEUE_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")


def _queue_csv(path: str) -> None:
    if not path:
        return
    with _CLOUD_QUEUE_LOCK:
        items = []
        if QUEUE_FILE.exists():
            try:
                data = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    items = [str(x) for x in data if isinstance(x, str)]
            except Exception:
                items = []
        if path not in items:
            items.append(path)
            QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
            QUEUE_FILE.write_text(json.dumps(items, indent=2), encoding="utf-8")


def _remove_queued_csv(path: str) -> None:
    """Remove only a server-accepted queued file; preserve all other data."""
    with _CLOUD_QUEUE_LOCK:
        if not QUEUE_FILE.exists():
            return
        try:
            items = json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return
        if isinstance(items, list):
            QUEUE_FILE.write_text(
                json.dumps([item for item in items if item != path], indent=2),
                encoding="utf-8",
            )


def _queued_csv_has_data_rows(path: str) -> bool:
    """Return False only for a readable CSV that has its header but no rows."""
    try:
        with open(path, newline="", encoding="utf-8") as handle:
            return next(gui_app.csv.DictReader(handle), None) is not None
    except OSError:
        return False
    except Exception:
        # Keep unreadable files queued so a transient read problem cannot lose it.
        return True


def _prune_empty_queued_csvs() -> list:
    """Do not submit header-only aborted surveys to the cloud API."""
    queue = _read_queue()
    kept = [path for path in queue if _queued_csv_has_data_rows(path)]
    if kept != queue:
        _write_queue(kept)
    return kept


def _write_cloud_status(
    ok: bool,
    message: str,
    csv_path: str = "",
    queued: bool = False,
    state: str = "",
) -> None:
    payload = {
        "timestamp": int(time.time()),
        "ok": bool(ok),
        "state": state or ("success" if ok else "failed"),
        "queued": bool(queued),
        "message": message,
        "csv_path": csv_path or "",
        "cloud_url": CLOUD_URL,
    }
    STATUS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print(f"[Cloud] {message}")


def _build_payload(csv_path: str):
    with open(csv_path, newline="") as handle:
        rows = list(gui_app.csv.DictReader(handle))
    station_no = ""
    station_code = ""
    for row in rows:
        station_no = (
            row.get("Station No")
            or row.get("Station Code")
            or row.get("station_no")
            or row.get("stationCode")
            or row.get("station")
            or ""
        ).strip()
        station_code = (
            row.get("Station Code")
            or row.get("station_code")
            or row.get("stationCode")
            or ""
        ).strip()
        if station_no:
            break
    if station_no:
        for row in rows:
            if "Station No" not in row:
                row["Station No"] = row.get("station_no") or station_no
            if row.get("Station No") and "station_no" not in row:
                row["station_no"] = row["Station No"]
            # The cloud API accepts camelCase aliases, but its old exporter
            # gives this alias precedence.  It must therefore carry the
            # dedicated Station Code, never the Station No.
            row_station_code = row.get("Station Code") or row.get("station_code") or ""
            if row_station_code:
                row["stationCode"] = row_station_code.strip()
            else:
                row.pop("stationCode", None)
    body = json.dumps({
        "filename": os.path.basename(csv_path),
        "station_no": station_no,
        "stationCode": station_code,
        "station_code": station_code,
        "station": station_no,
        "data": rows,
    }, separators=(",", ":")).encode("utf-8")
    return body, len(rows)


def _is_payload_too_large(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 413:
        return True
    msg = str(exc)
    return "error: 413" in msg or "413 Request Entity Too Large" in msg or "HTTP 413" in msg


def _send_curl(payload_bytes: bytes, timeout: int, use_gzip: bool = False):
    with tempfile.NamedTemporaryFile("wb", delete=False) as handle:
        handle.write(payload_bytes)
        payload_path = handle.name
    try:
        cmd = [
            "curl",
            "--fail",
            "--silent",
            "--show-error",
            "--max-time",
            str(int(timeout)),
            "--connect-timeout",
            "5",
            "-H",
            "Content-Type:application/json",
        ]
        if use_gzip:
            cmd.extend(["-H", "Content-Encoding:gzip"])
        cmd.extend(["--data-binary", f"@{payload_path}", CLOUD_URL])
        return subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        try:
            os.unlink(payload_path)
        except OSError:
            pass


def _post_payload(body: bytes, timeout: int = CLOUD_UPLOAD_TIMEOUT_SECS):
    use_gzip = len(body) > 4096
    wire_bytes = gzip.compress(body, compresslevel=6) if use_gzip else body
    result = _send_curl(wire_bytes, timeout, use_gzip=use_gzip)
    if result.returncode != 0 and use_gzip:
        detail_low = ((result.stderr or "") + (result.stdout or "")).lower()
        # Fall back to raw JSON only if the server explicitly rejects gzip encoding.
        if any(code in detail_low for code in ("415", "400", "501")) and (
            "gzip" in detail_low or "encoding" in detail_low or "unsupported" in detail_low
        ):
            result = _send_curl(body, timeout, use_gzip=False)
            wire_bytes = body
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        size_mb = len(wire_bytes) / (1024 * 1024)
        raise RuntimeError(f"curl upload failed ({result.returncode}, {size_mb:.2f} MB): {detail}")


def _format_cloud_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            detail = ""
        return f"HTTP {exc.code}: {detail}" if detail else f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, socket.gaierror) and getattr(reason, "errno", None) == -3:
            return "Cloud DNS error (errno -3): host name resolution failed"
    if _is_payload_too_large(exc):
        return f"HTTP 413 Request Entity Too Large ({exc}) - increase server upload body limit"
    return str(exc)


def _flush_cloud_queue(max_files: int = 1) -> int:
    queue = _prune_empty_queued_csvs()
    if not queue:
        return 0
    remaining = []
    deferred_oversized = []
    uploaded = 0
    for index, path in enumerate(queue):
        if not os.path.exists(path):
            continue
        if uploaded >= max_files:
            remaining.append(path)
            continue
        try:
            body, rows = _build_payload(path)
            _post_payload(body)
            uploaded += 1
            message = (
                f"Queued cloud upload successful: {os.path.basename(path)} "
                f"({rows} rows)."
            )
            _write_cloud_status(True, message, path)
        except Exception as exc:
            if _is_payload_too_large(exc):
                # Do not wedge newer smaller surveys behind an oversized 413 file.
                print(
                    f"[Cloud] Deferred oversized queued file (HTTP 413): "
                    f"{os.path.basename(path)}"
                )
                deferred_oversized.append(path)
                continue
            remaining.append(path)
            _write_cloud_status(
                False,
                f"Queued cloud upload still pending: {os.path.basename(path)}: "
                f"{_format_cloud_error(exc)}",
                path,
                queued=True,
            )
            remaining.extend(
                queued_path for queued_path in queue[index + 1:]
                if os.path.exists(queued_path)
            )
            break
    final_queue = remaining + deferred_oversized
    _write_queue(final_queue)
    return len(final_queue)


@functools.lru_cache(maxsize=512)
def _sanitize_css(text: str) -> str:
    if not any(token in text for token in ("letter-spacing", "line-spacing", "letter spacing")):
        return text
    text = re.sub(r"letter-spacing\s*:[^;]+;?", "", text)
    text = re.sub(r"line-spacing\s*:[^;]+;?", "", text)
    text = re.sub(r"letter\s+spacing\s*:[^;]+;?", "", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text


def _laser_calibration_state():
    if not LASER_CAL_FILE.exists():
        return {
            "factor": 1.0,
            "calibrated": True,
            "calibration_type": "default_120_to_280",
            "references": {"min_mm": 120.0, "max_mm": 280.0, "mm_per_count": LASER_DEFAULT_MPC},
            "min_mm": 120.0,
            "max_mm": 280.0,
            "mm_per_count": LASER_DEFAULT_MPC,
        }
    try:
        data = json.loads(LASER_CAL_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("calibration data must be a JSON object")

        if data.get("calibration_type") in ("default", "default_120_to_280"):
            mpc = float(data.get("mm_per_count", LASER_DEFAULT_MPC))
            offset_mm = float(data.get("track_gauge_offset_mm", data.get("offset_mm", DEFAULT_GAUGE_OFFSET_MM)))
            return {
                "factor": 1.0,
                "calibrated": True,
                "calibration_type": "default_120_to_280",
                "references": {
                    "min_mm": 120.0,
                    "max_mm": 280.0,
                    "mm_per_count": mpc,
                    "track_gauge_offset_mm": offset_mm,
                    "raw_at_max": float(data.get("raw_at_max", 782.0)),
                    "cal_max_mm": float(data.get("cal_max_mm", 237.4)),
                },
                "min_mm": 120.0,
                "max_mm": 280.0,
                "mm_per_count": mpc,
                "track_gauge_offset_mm": offset_mm,
            }

        if "raw_at_max" in data:
            raw_max = float(data["raw_at_max"])
            max_mm = float(data.get("max_mm", 237.4))
            mpc = float(data.get("mm_per_count", LASER_DEFAULT_MPC))
            offset_mm = float(data.get("track_gauge_offset_mm", data.get("offset_mm", DEFAULT_GAUGE_OFFSET_MM)))
            if not math.isfinite(raw_max):
                raise ValueError("raw_at_max must be a finite ADC value")
            references = {
                "raw_at_max": raw_max,
                "max_mm": max_mm,
                "mm_per_count": mpc,
                "track_gauge_offset_mm": offset_mm,
            }
            return {
                "factor": 1.0,
                "calibrated": True,
                "calibration_type": "single_point",
                "references": references,
                "max_mm": max_mm,
                "mm_per_count": mpc,
                "track_gauge_offset_mm": offset_mm,
            }

        factor = float(data.get("cal_factor", data.get("factor", 1.0)))
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Cannot read laser calibration file {LASER_CAL_FILE}: {exc}") from exc
    min_factor = 1.0 / (1.0 + LASER_CAL_TOLERANCE_PCT / 100.0)
    max_factor = 1.0 / (1.0 - LASER_CAL_TOLERANCE_PCT / 100.0)
    if not math.isfinite(factor) or not min_factor <= factor <= max_factor:
        raise RuntimeError(f"Invalid laser calibration factor in {LASER_CAL_FILE}: {factor}")
    return {"factor": factor, "calibrated": True, "calibration_type": "single_factor", "references": None, "max_mm": 280.0}


DEFAULT_GAUGE_OFFSET_MM = 1523.5


def _laser_gauge_from_points(raw, raw_max=None, max_mm=237.4, mm_per_count=LASER_DEFAULT_MPC, mode="default", offset_mm=DEFAULT_GAUGE_OFFSET_MM, **kwargs):
    if raw is None:
        return 0.0
    raw_val = float(raw)
    mpc = float(mm_per_count) if mm_per_count else LASER_DEFAULT_MPC
    offset = float(offset_mm) if offset_mm is not None else DEFAULT_GAUGE_OFFSET_MM
    if mode in ("default", "default_120_to_280") or raw_max is None:
        val = 280.0 - raw_val * mpc
        laser_mm = max(120.0, min(280.0, val))
    else:
        laser_mm = max(0.0, float(max_mm) - (raw_val - float(raw_max)) * mpc)
    return laser_mm + offset


_laser_gauge_from_two_point = _laser_gauge_from_points


def _laser_gauge_from_raw(raw, raw_plus, raw_zero, raw_minus, span_mm=40.0):
    clamped_raw = max(raw_minus, min(raw_plus, raw))
    min_mm = 200.0 - span_mm
    max_mm = 200.0 + span_mm
    if clamped_raw >= raw_zero:
        span = raw_plus - raw_zero
        if span <= 0:
            return 200.0
        return min_mm + (raw_plus - clamped_raw) * (200.0 - min_mm) / span
    span = raw_zero - raw_minus
    if span <= 0:
        return 200.0
    return 200.0 + (raw_zero - clamped_raw) * (max_mm - 200.0) / span


class SharedMemorySensorThread(gui_app.SensorThread):
    def __init__(self, cfg):
        super().__init__(cfg)
        self._stop = False
        self._bridge = SharedMemoryBridge(cfg)
        self._last_fault = ""
        self._needs_zero = False
        self._laser_cal_samples = []
        self._laser_cal_point = None

    def reset(self):
        super().reset()
        if hasattr(self, "_bridge") and self._bridge:
            self._bridge.reset_display_reference()

    def laser_read_raw(self):
        shm_raw = Path("/dev/shm/rail_adc_raw")
        try:
            if shm_raw.exists() and (time.time() - shm_raw.stat().st_mtime) < 5.0:
                raw = int(shm_raw.read_text(encoding="ascii").strip())
                if 0 <= raw <= int(LASER_ADC_MAX_RAW):
                    return raw
        except (OSError, ValueError):
            pass
        adc_path = os.environ.get("RAIL_ADC_PATH", "/sys/bus/iio/devices/iio:device0/in_voltage0_raw")
        try:
            raw = int(Path(adc_path).read_text(encoding="ascii").strip())
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Cannot read laser ADC value from {adc_path}: {exc}") from exc
        if not 0 <= raw <= int(LASER_ADC_MAX_RAW):
            raise RuntimeError(f"Laser ADC value {raw} is outside 0..{int(LASER_ADC_MAX_RAW)}")
        return raw

    def laser_gauge_readout(self):
        raw = self.laser_read_raw()
        calibration = _laser_calibration_state()
        cal_type = calibration.get("calibration_type", "default_120_to_280")
        mpc = calibration.get("mm_per_count", LASER_DEFAULT_MPC)
        offset_mm = calibration.get("track_gauge_offset_mm", DEFAULT_GAUGE_OFFSET_MM)
        if cal_type in ("default", "default_120_to_280"):
            gauge_mm = _laser_gauge_from_points(raw, mm_per_count=mpc, mode="default", offset_mm=offset_mm)
            corrected = raw
        elif calibration["references"] is not None and "raw_at_max" in calibration["references"]:
            refs = calibration["references"]
            raw_max = refs["raw_at_max"]
            max_mm = refs.get("max_mm", 237.4)
            gauge_mm = _laser_gauge_from_points(raw, raw_max=raw_max, max_mm=max_mm, mm_per_count=mpc, mode="single_point", offset_mm=offset_mm)
            corrected = raw
        else:
            gauge_mm = _laser_gauge_from_points(raw, mm_per_count=mpc, mode="default", offset_mm=offset_mm)
            corrected = raw
        return {
            "raw": raw,
            "corrected_raw": corrected,
            "gauge_mm": gauge_mm,
            "calibrated": calibration["calibrated"],
            "factor": calibration["factor"],
            "calibration_type": cal_type,
        }

    def begin_laser_calibration(self, point):
        if point not in ("min", "mid", "max", "plus40", "zero", "minus40", "plus80", "minus80"):
            raise ValueError(f"Unsupported laser calibration point: {point}")
        self._laser_cal_point = point
        self._laser_cal_samples = []

    def cancel_laser_calibration(self):
        self._laser_cal_point = None
        self._laser_cal_samples = []

    def sample_laser_calibration(self):
        if self._laser_cal_point is None:
            raise RuntimeError("No laser calibration capture is active")
        self._laser_cal_samples.append(self.laser_read_raw())
        return len(self._laser_cal_samples)

    def finish_laser_calibration(self):
        if self._laser_cal_point is None:
            raise RuntimeError("No laser calibration capture is active")
        point = self._laser_cal_point
        samples = self._laser_cal_samples
        self._laser_cal_point = None
        self._laser_cal_samples = []
        if len(samples) != LASER_CAL_SAMPLES:
            raise RuntimeError(f"Expected {LASER_CAL_SAMPLES} samples, received {len(samples)}")
        spread = max(samples) - min(samples)
        if spread > LASER_CAL_MAX_SPREAD:
            raise RuntimeError(
                f"ADC readings were unstable (spread {spread}; maximum {LASER_CAL_MAX_SPREAD})"
            )
        measured_raw = sum(samples) / len(samples)
        if not math.isfinite(measured_raw):
            raise RuntimeError("Calibration mean is not a finite ADC reading")
        return {
            "point": point,
            "measured_mean_raw": measured_raw,
            "sample_count": len(samples),
            "sample_min_raw": min(samples),
            "sample_max_raw": max(samples),
        }

    def save_laser_calibration(self, captures):
        if "max" in captures:
            mean_max = float(captures["max"]["measured_mean_raw"])
            if not (math.isfinite(mean_max) and 0.0 <= mean_max <= LASER_ADC_MAX_RAW):
                raise RuntimeError("MAX capture mean is outside the ADC range")
            payload = {
                "cal_factor": 1.0,
                "calibration_type": "single_point",
                "cal_reference_point": "max",
                "max_mm": 237.4,
                "raw_at_max": round(mean_max, 1),
                "mm_per_count": LASER_DEFAULT_MPC,
                "captures": {
                    "max": {
                        "measured_mean_raw": round(mean_max, 1),
                        "sample_count": int(captures["max"]["sample_count"]),
                        "sample_min_raw": int(captures["max"]["sample_min_raw"]),
                        "sample_max_raw": int(captures["max"]["sample_max_raw"]),
                    },
                },
            }
            LASER_CAL_FILE.parent.mkdir(parents=True, exist_ok=True)
            temporary = LASER_CAL_FILE.with_name(LASER_CAL_FILE.name + ".tmp")
            temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, LASER_CAL_FILE)
            return payload
        raise RuntimeError("No MAX capture available to save")

        point_to_key = {
            "plus40": "raw_at_plus40",
            "zero": "raw_at_zero",
            "minus40": "raw_at_minus40",
        }
        # Allow either plus40/zero/minus40 or plus80/zero/minus80
        if set(captures) == {"plus80", "zero", "minus80"}:
            point_to_key = {
                "plus80": "raw_at_plus40",
                "zero": "raw_at_zero",
                "minus80": "raw_at_minus40",
            }
        elif set(captures) != set(point_to_key):
            raise RuntimeError("Capture MIN and MAX before saving the calibration")
        references = {}
        capture_data = {}
        for point, key in point_to_key.items():
            capture = captures[point]
            mean = float(capture["measured_mean_raw"])
            if not math.isfinite(mean) or not 0.0 <= mean <= LASER_ADC_MAX_RAW:
                raise RuntimeError(f"{point} capture mean is outside the ADC range")
            references[key] = mean
            capture_data[point] = {
                "measured_mean_raw": mean,
                "sample_count": int(capture["sample_count"]),
                "sample_min_raw": int(capture["sample_min_raw"]),
                "sample_max_raw": int(capture["sample_max_raw"]),
            }
        if not references["raw_at_plus40"] > references["raw_at_zero"] > references["raw_at_minus40"]:
            raise RuntimeError(
                "Raw readings must decrease in order from +40 to 0 to -40. "
                "Check point placement, sensor direction, and ADC signal."
            )
        # Store backward-compatible +80/-80 keys too
        references["raw_at_plus80"] = references["raw_at_plus40"]
        references["raw_at_minus80"] = references["raw_at_minus40"]
        LASER_CAL_FILE.parent.mkdir(parents=True, exist_ok=True)
        temporary = LASER_CAL_FILE.with_name(LASER_CAL_FILE.name + ".tmp")
        payload = {
            "cal_factor": 1.0,
            "cal_span_mm": 40.0,
            "calibration_type": "three_point",
            **references,
            "captures": capture_data,
        }
        try:
            temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            os.replace(temporary, LASER_CAL_FILE)
        except OSError as exc:
            raise RuntimeError(f"Cannot save laser calibration to {LASER_CAL_FILE}: {exc}") from exc
        return payload

    def stop(self):
        self._stop = True
        self._bridge.close()

    def reset(self):
        raw_total = self._raw_total
        super().reset()
        self._raw_total = raw_total
        self._bridge.reset_display_reference()
        self._needs_zero = False

    def begin_encoder_calibration(self):
        return self._bridge.begin_encoder_calibration()

    def encoder_calibration_readout(self, start_count):
        return self._bridge.encoder_calibration_readout(start_count)

    def finish_encoder_calibration(self, start_count, true_m):
        result = self._bridge.finish_encoder_calibration(start_count, true_m)
        gui_app.save_cfg(self.cfg)
        return result

    def set_encoder_factor(self, factor, calibrated=True):
        self._bridge.set_encoder_factor(factor, calibrated)
        gui_app.save_cfg(self.cfg)

    def _emit_fault(self, message: str) -> None:
        if message != self._last_fault:
            self._last_fault = message
            self.fault.emit(message)

    def run(self):
        poll_ms = max(1, int(1000 / 10))
        while not self._stop:
            try:
                if self._needs_zero:
                    self._emit_fault("Calibrating inclinometer zero...")
                    self._bridge.calibrate_zero()
                    self._needs_zero = False
                    self._emit_fault("")
            except TimeoutError as exc:
                self._timeout_streak = getattr(self, "_timeout_streak", 0) + 1
                if self._timeout_streak >= 3:
                    self._emit_fault(str(exc))
                time.sleep(0.2)
                continue
            except Exception as exc:
                self._emit_fault(str(exc))
                time.sleep(0.5)
                continue
            self._timeout_streak = 0

            try:
                sample = self._bridge.next_display_sample()
                self._raw_total = int(sample["encoder_count"])
                self.motion.emit(self._bridge.is_moving(sample))
                if not sample["scl_ok"]:
                    self._emit_fault("SCL3300 backend not ready")
                elif not sample["encoder_ok"]:
                    self._emit_fault("Encoder backend not ready")
                else:
                    # A recovered sensor must clear the prior red indicator.
                    self._emit_fault("")
                self.data_ready.emit(sample)
            except TimeoutError as exc:
                self._timeout_streak = getattr(self, "_timeout_streak", 0) + 1
                if self._timeout_streak >= 3:
                    self._emit_fault(str(exc))
                time.sleep(0.2)
                continue
            except Exception as exc:
                self._emit_fault(str(exc))
                time.sleep(0.5)
                continue
            self._timeout_streak = 0
            self.msleep(poll_ms)


def sanitize_stylesheet() -> None:
    gui_app.SS = _sanitize_css(gui_app.SS)


def patch_qt_stylesheet_calls() -> None:
    original = gui_app.QWidget.setStyleSheet

    def patched(self, style):
        if not isinstance(style, str):
            return original(self, style)
        return original(self, _sanitize_css(style))

    gui_app.QWidget.setStyleSheet = patched


def safe_apply_screen_geometry(self) -> None:
    app = gui_app.QApplication.instance()
    screen = app.primaryScreen() if app is not None else None
    if screen is None:
        return
    geom = screen.availableGeometry()
    self.setGeometry(geom)
    self.setMinimumSize(geom.size())
    gui_app.W = geom.width()
    gui_app.H = geom.height()
    gui_app.SCREEN_W = gui_app.W
    gui_app.SCREEN_H = gui_app.H


class BufferedCSVLogger(gui_app.CSVLogger):
    def start(self, directory, hl_sec=30, sampling_distance_m=None):
        if sampling_distance_m is not None:
            self.sampling_distance_m = float(sampling_distance_m)
        self._last_logged_dist = None
        os.makedirs(directory, exist_ok=True)
        safe_ts = gui_app.datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        filename = f"BLE_{safe_ts}.csv"
        station_values = dict(getattr(self, "_station_values", {}) or {})
        ref_type = getattr(self, "_ref_type", "")
        ref_value = getattr(self, "_ref_value", "")
        self.path = os.path.join(directory, filename)
        self._f = open(self.path, "w", newline="", encoding="utf-8")
        self._w = gui_app.csv.DictWriter(self._f, fieldnames=CSV_FIELDS)
        self._w.writeheader()
        self._hl_s = hl_sec
        self._next_hl = time.time() + hl_sec
        self._mark = []
        self.count = 0
        self._unflushed = 0
        self._station_values = station_values
        self._ref_type = ref_type
        self._ref_value = ref_value

    def write(self, d):
        if not self._w:
            return
        raw_dist = d.get("dist", 0.0)
        try:
            curr_dist = float(raw_dist)
        except (ValueError, TypeError):
            curr_dist = 0.0

        step = max(0.25, getattr(self, "sampling_distance_m", 0.25))
        # Keep the original 5 mm tolerance for encoder rounding at each step.
        if self._last_logged_dist is not None:
            delta = abs(curr_dist - self._last_logged_dist)
            if delta < (step - 0.005):
                return
            num_steps = max(1, int(round(delta / step)))
            direction = 1.0 if curr_dist >= self._last_logged_dist else -1.0
            self._last_logged_dist += direction * num_steps * step
        else:
            self._last_logged_dist = curr_dist

        gauge_num = round(float(d.get("raw_gauge_mm", d.get("gauge", 0.0))), 2)
        cross_num = round(float(d.get("cross", d.get("raw_cross_mm", 0.0))), 2)
        twist_num = round(float(d.get("raw_twist_mm_m", d.get("twist", 0.0))), 2)
        cross = cross_num
        twist = twist_num
        cfg_obj = self._track_app.cfg if hasattr(self, "_track_app") and self._track_app else None
        row = {
            "Sample No": self.count + 1,
            "Date & Time": gui_app.datetime.now().strftime("%d-%m-%Y %H:%M:%S"),
            **_station_metadata_for_row(self._station_values, self.count == 0),
            "Latitude": f"{float(d.get('lat', 0.0)):.5f}",
            "Longitude": f"{float(d.get('lon', 0.0)):.5f}",
            "Distance": f"{float(d.get('dist', 0.0)):.2f}",
            "Gauge": f"{gauge_num:.2f}",
            "Gauge Status": gui_app.get_parameter_status("Gauge", gauge_num, cfg=cfg_obj),
            "Crosslevel": f"{cross_num:.2f}",
            "Crosslevel Status": gui_app.get_parameter_status("Crosslevel", cross_num, cfg=cfg_obj),
            "Twist": f"{twist_num:.2f}",
            "Twist Status": gui_app.get_parameter_status("Twist", twist_num, cfg=cfg_obj),
            "Twist Start Distance (m)": _format_optional_float(d.get("twist_start_dist_m")),
            "Twist Start Crosslevel (mm)": _format_optional_float(d.get("twist_start_cross_mm")),
            "Twist End Distance (m)": _format_optional_float(d.get("twist_end_dist_m")),
            "Twist End Crosslevel (mm)": _format_optional_float(d.get("twist_end_cross_mm")),
            "Twist Distance (m)": _format_optional_float(d.get("twist_distance_m")),
        }
        self._w.writerow(row)
        self._unflushed += 1
        if self._unflushed >= CSV_FLUSH_ROWS:
            self._f.flush()
            self._unflushed = 0
        self.count += 1

    def stop(self):
        if self._f:
            self._f.flush()
            try:
                os.fsync(self._f.fileno())
            except OSError:
                pass
        saved_path = self.path
        super().stop()
        return saved_path


class CloudPushThread(gui_app.QThread):
    done = gui_app.pyqtSignal(bool, str)
    progress = gui_app.pyqtSignal(str)

    def __init__(self, csv_path, parent=None, queued_retry=False):
        super().__init__(parent)
        self.csv_path = csv_path
        self.queued_retry = bool(queued_retry)

    def run(self):
        global CLOUD_URL
        CLOUD_URL = _get_configured_cloud_url()
        if not CLOUD_URL:
            self.done.emit(False, "Cloud URL not configured")
            return
        if not self.csv_path or not os.path.exists(self.csv_path):
            self.done.emit(False, "No CSV file to upload")
            return
        try:
            body, rows_count = _build_payload(self.csv_path)
        except Exception as exc:
            msg = f"CSV read failed: {exc}"
            _write_cloud_status(False, msg, self.csv_path)
            self.done.emit(False, msg)
            return

        filename = os.path.basename(self.csv_path)
        _write_cloud_status(
            False, f"Uploading current survey: {filename}", self.csv_path,
            state="uploading",
        )
        total_attempts = len(CLOUD_RETRY_DELAYS) + 1
        for attempt in range(total_attempts):
            try:
                _post_payload(body)
                msg = f"Cloud upload successful: {filename} ({rows_count} rows)."
                _write_cloud_status(True, msg, self.csv_path)
                if self.queued_retry:
                    _remove_queued_csv(self.csv_path)
                else:
                    try:
                        remaining = _flush_cloud_queue(max_files=1)
                        if remaining:
                            print(
                                f"[Cloud] Current survey uploaded; "
                                f"{remaining} older file(s) remain queued."
                            )
                    except Exception as exc:
                        print(f"[Cloud] Current survey uploaded; queue retry failed: {exc}")
                self.done.emit(True, msg)
                return
            except Exception as exc:
                if _is_payload_too_large(exc) or attempt == total_attempts - 1:
                    reason = _format_cloud_error(exc)
                    _queue_csv(self.csv_path)
                    queued_msg = (
                        f"Cloud upload failed for {filename}: {reason}. "
                        "Saved locally and queued for retry."
                    )
                    _write_cloud_status(False, queued_msg, self.csv_path, queued=True)
                    self.done.emit(False, queued_msg)
                    return
                retry_number = attempt + 1
                delay = CLOUD_RETRY_DELAYS[attempt]
                for remaining_seconds in range(delay, 0, -1):
                    self.progress.emit(
                        f"Upload attempt failed. Retry {retry_number}/3 "
                        f"starts in {remaining_seconds} second(s)…"
                    )
                    time.sleep(1)
                self.progress.emit(f"Retry {retry_number}/3 uploading…")


class CloudQueueRetryThread(gui_app.QThread):
    """Retry queued surveys only after the operator confirms it in the GUI."""
    done = gui_app.pyqtSignal(int, int, str)
    progress = gui_app.pyqtSignal(str)

    def run(self):
        before = len(_read_queue())
        if not before:
            self.done.emit(0, 0, "No queued cloud upload remains.")
            return
        for attempt in range(len(CLOUD_RETRY_DELAYS) + 1):
            try:
                remaining = _flush_cloud_queue(max_files=1)
            except Exception as exc:
                remaining = before
                last_error = _format_cloud_error(exc)
            else:
                if len(remaining) < before:
                    self.done.emit(1, len(remaining), "Queued cloud upload successful.")
                    return
                last_error = "cloud server did not accept the queued file"
            if attempt == len(CLOUD_RETRY_DELAYS):
                self.done.emit(0, len(remaining), f"Queued cloud upload failed: {last_error}.")
                return
            retry_number = attempt + 1
            delay = CLOUD_RETRY_DELAYS[attempt]
            for remaining_seconds in range(delay, 0, -1):
                self.progress.emit(
                    f"Queued upload failed. Retry {retry_number}/3 "
                    f"starts in {remaining_seconds} second(s)…"
                )
                time.sleep(1)
            self.progress.emit(f"Queued upload retry {retry_number}/3 uploading…")


class CloudPushUiBridge(gui_app.QObject):
    """Deliver worker-thread upload signals safely on the GUI thread."""
    def __init__(self, track_app, notify):
        super().__init__(track_app)
        self.track_app = track_app
        self.notify = notify

    def on_progress(self, text):
        _show_cloud_progress(self.track_app, text)

    def on_done(self, ok, message):
        _cloud_done(self.track_app, ok, message, notify=self.notify)


class CloudQueueRetryUiBridge(gui_app.QObject):
    """Deliver queued-retry worker signals safely on the GUI thread."""
    def __init__(self, track_app):
        super().__init__(track_app)
        self.track_app = track_app

    def on_progress(self, text):
        _show_cloud_progress(self.track_app, text)

    def on_done(self, uploaded, remaining, message):
        _queue_retry_done(self.track_app, uploaded, remaining, message)


class UsbExportThread(gui_app.QThread):
    done = gui_app.pyqtSignal(int, str)

    def __init__(self, command, parent=None):
        super().__init__(parent)
        self.command = list(command)

    def run(self):
        try:
            result = subprocess.run(
                self.command,
                capture_output=True,
                text=True,
                timeout=180,
            )
            detail = (result.stdout or result.stderr or "").strip()
            self.done.emit(int(result.returncode), detail)
        except subprocess.TimeoutExpired:
            self.done.emit(-1, "Export timed out. Do not remove the USB drive; try again.")
        except Exception as exc:
            self.done.emit(-2, str(exc))


class RuntimeNetThread(gui_app.NetThread):
    queue_retry_due = gui_app.pyqtSignal()

    def __init__(self, cfg):
        super().__init__(cfg)
        self._stop = False
        self._last_queue_prompt = 0.0
        self._recording = False

    def set_recording(self, recording: bool):
        self._recording = bool(recording)

    def stop(self):
        self._stop = True

    def run(self):
        while not self._stop:
            cloud_ok = self._ping()
            self.status.emit(self._lte(), self._vpn())
            if cloud_ok and not self._recording and not gui_app.HW_SIM and CLOUD_URL:
                now = time.time()
                if (now - self._last_queue_prompt) >= 60.0 and _read_queue():
                    self._last_queue_prompt = now
                    self.queue_retry_due.emit()
            self.sleep(15)

    def _ping(self):
        if gui_app.HW_SIM or not CLOUD_URL:
            return True
        root_url = _cloud_root(CLOUD_URL).rstrip("/")
        for check_url in [
            root_url + "/health",
            root_url + "/",
            root_url + "/api/survey",
        ]:
            try:
                request = urllib.request.Request(
                    check_url,
                    method="GET",
                    headers={"User-Agent": "RailInspection-BBB/1.0"},
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    if response.status in {200, 204, 301, 302, 400, 404}:
                        return True
            except urllib.error.HTTPError:
                return True
            except Exception:
                pass
        return False


def save_inclinometer_calibration(calibration):
    INCL_CAL_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = INCL_CAL_FILE.with_name(INCL_CAL_FILE.name + ".tmp")
    try:
        with temporary.open("w", encoding="utf-8") as output:
            json.dump(calibration, output, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(str(temporary), str(INCL_CAL_FILE))
    finally:
        if temporary.exists():
            temporary.unlink()


def load_runtime_cfg():
    cfg = _BASE_LOAD_CFG()
    if not INCL_CAL_FILE.exists():
        return cfg
    try:
        calibration = json.loads(INCL_CAL_FILE.read_text(encoding="utf-8"))
        offset = float(calibration["zero_offset_mm"])
        factor = float(calibration.get("scale_factor", 1.0))
        if not math.isfinite(offset) or not math.isfinite(factor):
            raise ValueError("offset and scale factor must be finite")
        if not 0.1 <= factor <= 5.0:
            raise ValueError("scale factor must be between 0.1 and 5.0")
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Invalid inclinometer calibration file {INCL_CAL_FILE}: {exc}"
        ) from exc
    cfg["incl"].update({
        "offset": offset,
        "factor": factor,
        "calibrated": True,
        "reference_mm": float(calibration.get("target_ref_mm", 0.0)),
        "calibration_method": calibration.get("method", "external"),
    })
    return cfg


def configure_permissible_limits(cfg):
    """Apply rail_config.json limits to the live status colours."""
    gui_app.sync_runtime_thresholds(cfg)


class RuntimeInclinCal(gui_app.QWidget):
    saved = gui_app.pyqtSignal(str, dict)

    def __init__(self, cfg):
        super().__init__()
        self.cfg = cfg
        self._bridge = None
        self._zero_captured = False
        self._reference_captured = False
        self._zero_stats = None
        self._reference_stats = None

        lay = gui_app.QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(12)

        lay.addWidget(gui_app._lbl(
            "Static calibration: hold the trolley still on a verified 0 mm fixture, "
            "capture ZERO, then capture a known signed reference (20-200 mm). "
            "Each capture uses 100 samples at 20 Hz and rejects spread above 1 mm. "
            "For same-spot 180-degree reversal, use the inclinometer monitor CLI.",
            "#555", 9))

        method = cfg["incl"].get("calibration_method", "")
        method_text = f" ({method})" if method else ""
        self._status = gui_app._lbl(
            f"Status: {'calibrated' if cfg['incl'].get('calibrated') else 'not calibrated'}"
            f"{method_text}", gui_app.AMBER, 9, True)
        lay.addWidget(self._status)

        self._live = gui_app._lbl("Live backend stats: --", "#4A5568", 9)
        lay.addWidget(self._live)

        row = gui_app.QHBoxLayout()
        row.addWidget(gui_app._lbl("Persistent zero offset:", "#4A5568", 10, True))
        self._offset_s = gui_app.Stepper(
            cfg["incl"].get("offset", 0.0), step=0.01, dec=3,
            lo=-500.0, hi=500.0, unit="mm", title="INCLINATION ZERO OFFSET")
        self._offset_s.changed.connect(self._offset_changed)
        row.addWidget(self._offset_s, 1)
        lay.addLayout(row)

        row = gui_app.QHBoxLayout()
        row.addWidget(gui_app._lbl("Calibration factor:", "#4A5568", 10, True))
        self._factor_s = gui_app.Stepper(
            cfg["incl"].get("factor", 1.0), step=0.001, dec=3,
            lo=0.1, hi=5.0, unit="x", title="INCLINATION SCALE FACTOR")
        self._factor_s.changed.connect(self._reference_invalidated)
        row.addWidget(self._factor_s, 1)
        lay.addLayout(row)

        row = gui_app.QHBoxLayout()
        row.addWidget(gui_app._lbl("Reference cross-level:", "#4A5568", 10, True))
        self._reference_s = gui_app.Stepper(
            cfg["incl"].get("reference_mm", 0.0), step=0.1, dec=1,
            lo=-200.0, hi=200.0, unit="mm", title="REFERENCE CROSS LEVEL")
        self._reference_s.changed.connect(self._reference_invalidated)
        row.addWidget(self._reference_s, 1)
        lay.addLayout(row)

        presets = gui_app.QHBoxLayout()
        presets.setSpacing(6)
        presets.addWidget(gui_app._lbl("Presets:", "#718096", 9, True))
        for p_val, p_lbl in [(25.0, "+25 mm"), (50.0, "+50 mm"), (80.0, "+80 mm"), (100.0, "+100 mm"), (-50.0, "-50 mm")]:
            p_btn = gui_app.QPushButton(p_lbl)
            p_btn.setFixedHeight(34)
            p_btn.setStyleSheet(
                "QPushButton { background:#F1F5F9; border:1px solid #CBD5E1; border-radius:6px;"
                " color:#1E293B; font-size:10pt; font-weight:bold; padding:0 8px; }"
                "QPushButton:hover { background:#E2E8F0; }"
                "QPushButton:pressed { background:#CBD5E1; }"
            )
            p_btn.clicked.connect(lambda _, v=p_val: self._apply_preset_ref(v))
            presets.addWidget(p_btn)
        presets.addStretch()
        lay.addLayout(presets)

        buttons = gui_app.QGridLayout()
        buttons.setSpacing(8)

        capture_zero = gui_app._btn("CAPTURE ZERO", "BA", 48)
        capture_zero.clicked.connect(self._capture_zero)
        buttons.addWidget(capture_zero, 0, 0)

        capture_ref = gui_app._btn("CAPTURE REFERENCE", "BA", 48)
        capture_ref.clicked.connect(self._capture_reference)
        buttons.addWidget(capture_ref, 0, 1)

        save = gui_app._btn("SAVE CALIBRATION", "BA", 48)
        save.clicked.connect(self._save)
        buttons.addWidget(save, 1, 0, 1, 2)

        lay.addLayout(buttons)
        lay.addStretch()

    def _bridge_for_cal(self):
        if self._bridge is None:
            self._bridge = SharedMemoryBridge({})
        return self._bridge

    def _capture_stats(self):
        self._status.setText("Status: capturing stationary inclinometer samples...")
        bridge = self._bridge_for_cal()
        stats = bridge.capture_raw_cross_stats(
            sample_count=INCL_CAL_SAMPLES,
            interval_s=INCL_CAL_SAMPLE_INTERVAL_S,
        )
        if stats["pkpk_mm"] > INCL_CAL_MAX_PKPK_MM:
            raise RuntimeError(
                f"Reading was not stable (peak-to-peak {stats['pkpk_mm']:.2f} mm; "
                f"limit {INCL_CAL_MAX_PKPK_MM:.1f} mm). Keep the trolley still and retry."
            )
        calibrated = (
            stats["mean_mm"] - self._offset_s.value()
        ) * self._factor_s.value()
        angle = math.degrees(math.asin(calibrated / GAUGE_NOMINAL_MM))
        self._live.setText(
            f"Capture: raw={stats['mean_mm']:.3f} mm  "
            f"corrected={calibrated:.3f} mm  angle={angle:.4f} deg  "
            f"spread={stats['pkpk_mm']:.3f} mm  n={stats['samples']}")
        return stats

    def _capture_zero(self):
        self._zero_captured = False
        self._reference_captured = False
        try:
            stats = self._capture_stats()
            self._offset_s.set_value(stats["mean_mm"])
            self._zero_stats = stats
            self._zero_captured = True
            self._status.setText(f"Status: zero captured at {stats['mean_mm']:.3f} mm")
        except (OSError, RuntimeError, ValueError) as exc:
            self._status.setText(f"Status: zero capture failed: {exc}")

    def _capture_reference(self):
        self._reference_captured = False
        if not self._zero_captured:
            self._status.setText("Status: capture zero on a verified level fixture first.")
            return
        try:
            stats = self._capture_stats()
            offset = self._offset_s.value()
            target = self._reference_s.value()
            factor = compute_inclination_factor(stats["mean_mm"], offset, target)
            self._factor_s.set_value(factor)
            self._reference_stats = stats
            self._reference_captured = True
            self._status.setText(
                f"Status: reference captured, factor set to {factor:.3f} for target {target:.1f} mm")
        except (OSError, RuntimeError, ValueError) as exc:
            self._status.setText(f"Status: reference capture failed: {exc}")

    def _save(self):
        if not self._zero_captured or not self._reference_captured:
            self._status.setText(
                "Status: capture a stable zero and a stable known nonzero reference before saving.")
            return
        calibration = {
            "zero_offset_mm": self._offset_s.value(),
            "zero_offset_deg": math.degrees(math.asin(
                self._offset_s.value() / GAUGE_NOMINAL_MM
            )),
            "scale_factor": self._factor_s.value(),
            "gauge_mm": GAUGE_NOMINAL_MM,
            "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
            "method": "ui_zero_reference",
            "samples": min(
                self._zero_stats["samples"], self._reference_stats["samples"]
            ),
            "zero_spread_mm": self._zero_stats["pkpk_mm"],
            "reference_spread_mm": self._reference_stats["pkpk_mm"],
            "target_ref_mm": self._reference_s.value(),
            "reference_mean_mm": self._reference_stats["mean_mm"],
        }
        try:
            save_inclinometer_calibration(calibration)
        except OSError as exc:
            self._status.setText(f"Status: could not save calibration file: {exc}")
            return
        self.cfg["incl"].update({
            "offset": self._offset_s.value(),
            "factor": self._factor_s.value(),
            "reference_mm": self._reference_s.value(),
            "calibrated": True,
            "calibration_method": "ui_zero_reference",
        })
        gui_app.save_cfg(self.cfg)
        self._status.setText("Status: inclination calibration saved")
        self.saved.emit("incl", self.cfg["incl"])

    def _offset_changed(self, _value):
        self._zero_captured = False
        self._reference_captured = False
        self._status.setText("Status: offset changed; capture zero and reference again.")

    def _reference_invalidated(self, _value):
        if self._zero_captured:
            self._reference_captured = False
            self._status.setText("Status: calibration value changed; capture reference again.")

    def _apply_preset_ref(self, val):
        self._reference_s.set_value(val)
        self._reference_invalidated(val)


def _refresh_latest_data(self):
    # When display is sleeping to save power, pause dashboard redraws
    if getattr(self, "_screen_off", False):
        return
    session_state = (self.logger.count, self.sensor.active, self.logger.path or "")
    if session_state != getattr(self, "_rendered_session_state", None):
        self.dash.set_session(*session_state)
        self._rendered_session_state = session_state

    # When survey is NOT active (IDLE / STOPPED / PAUSED), do not update dashboard cards
    if not getattr(self.sensor, "active", False):
        return

    latest = getattr(self, "_latest_sensor_data", None)
    if latest is None:
        return
    if latest != getattr(self, "_rendered_sensor_data", None):
        self.dash.update_data(latest)
        card = getattr(self.dash, "_cards", {}).get("twist")
        if card is not None:
            values = (
                latest.get("twist_start_dist_m"),
                latest.get("twist_start_cross_mm"),
                latest.get("twist_end_dist_m"),
                latest.get("twist_end_cross_mm"),
                latest.get("twist_distance_m"),
            )
            if all(value is not None for value in values):
                start_dist, start_cross, end_dist, end_cross, measured_dist = map(float, values)
                tooltip = (
                    "Twist = (end cross-level - start cross-level) / measured encoder distance\n"
                    f"({end_cross:.3f} - {start_cross:.3f}) mm / {measured_dist:.4f} m\n"
                    f"Start: {start_cross:.3f} mm at {start_dist:.4f} m\n"
                    f"End: {end_cross:.3f} mm at {end_dist:.4f} m\n"
                    "3 m is the target interval; the denominator is the actual distance."
                )
            else:
                tooltip = "Twist uses cross-level change divided by the actual encoder distance between samples."
            card.setToolTip(tooltip)
            for child in card.findChildren(gui_app.QWidget):
                child.setToolTip(tooltip)
        self._rendered_sensor_data = dict(latest)
    if self.stack.currentWidget() is self.entry:
        self.entry.push_sensor_data(latest)


def optimized_on_data(self, d):
    self._latest_sensor_data = d
    if getattr(self.sensor, "active", False):
        for key in self.history:
            if key in d:
                self.history[key].append(d[key])
                if len(self.history[key]) > 5000:
                    self.history[key].pop(0)

        _apply_station_reference(self)
        self.logger.write(d)


def optimized_metric_refresh(self, val):
    self._last_raw_val = val
    display = str(val)
    band_sig = (
        gui_app._GAUGE_BAND.get("mode"),
        gui_app._GAUGE_BAND.get("min_abs"),
        gui_app._GAUGE_BAND.get("max_abs"),
        gui_app._THRESH.get(self.key),
    )
    if getattr(self, "_last_display", None) == display and getattr(self, "_last_band_sig", None) == band_sig:
        return

    try:
        fval = float(val)
        level = gui_app.metric_alarm_state(self.key, fval)
    except (ValueError, TypeError):
        level = "nominal"

    if level == "alarm":
        state = ("alarm", gui_app.RED, "ALERT", "QFrame#Card{background:#FFEBEE; border:1px solid #DDE3EA; border-left:4px solid " + gui_app.RED + "; border-radius:10px;}", "⚠  ALERT")
    elif level == "warn":
        state = ("warn", gui_app.WARN, "MONITOR", "QFrame#Card{background:#FFF3E0; border:1px solid #DDE3EA; border-left:4px solid " + gui_app.WARN + "; border-radius:10px;}", "△  WARN")
    else:
        state = ("nominal", gui_app.NEON, "NOMINAL", "QFrame#Card{background:#FFFFFF; border:1px solid #DDE3EA; border-left:4px solid " + gui_app.NEON + "; border-radius:10px;}", "")

    font_size = gui_app.MetricCard._font_size_for_text(display)
    visual_key = (state, font_size)
    if getattr(self, "_last_visual_state", None) != visual_key:
        _, color, badge, bg, alert = state
        self._apply_badge(badge, color)
        # Numeric readings follow the state colour. Unit labels remain black.
        self._apply_val_style(color, font_size=font_size)
        self._apply_unit_style()
        self._alert.setText(alert)
        self.setStyleSheet(bg)
        self._last_visual_state = visual_key

    self._val.setText(display)
    self._last_display = display
    self._last_band_sig = band_sig


def optimized_dash_session(self, n, running, path=""):
    state = (n, running)
    if getattr(self, "_last_session_state", None) == state:
        return
    col = gui_app.NEON if running else "#8A94A6"
    icon = "●  REC" if running else "○  IDLE"
    self._stat.setText(f"{icon}  {n} pts")
    self._stat.setStyleSheet(
        f"color:{col}; font-family:'Roboto Mono','Courier New',monospace;"
        f" font-size:10pt; font-weight:500;")
    self._last_session_state = state


def optimized_entry_push(self, d):
    if d == getattr(self, "_last_sensor_data", None):
        return
    self._last_sensor_data = dict(d)
    for key, _, sensor_key, _, _, _ in gui_app._PARAM_TABLES:
        if sensor_key in d and key in self._tables:
            self._tables[key].push_value(d[sensor_key])


def _extract_station_reference(entry_page):
    try:
        values = entry_page._station_params.get_values()
        values.update(getattr(entry_page, "_feature_panel", {}).get_values() if hasattr(entry_page, "_feature_panel") else {})
    except Exception:
        return "", "", {}
    values = {k: str(v).strip() for k, v in values.items()}
    ref_type = ""
    ref_value = ""
    for key, label in STATION_REF_PRIORITY:
        if values.get(key):
            ref_type = label
            ref_value = values.get(key, "")
            break
    if not ref_type and values.get("Chainage"):
        ref_type = "Chainage"
        ref_value = values.get("Chainage", "")
    return ref_type, ref_value, values


def _entry_values_from_track_app(track_app):
    # A new recording must use the values presently shown in Data Entry.
    # Do not let an older saved snapshot override a blank/new form.
    if hasattr(track_app, "entry"):
        return _extract_station_reference(track_app.entry)

    saved_values = dict(getattr(track_app, "_runtime_saved_entry_values", {}) or {})
    if saved_values:
        values = {k: str(v).strip() for k, v in saved_values.items()}
        ref_type = ""
        ref_value = ""
        for key, label in STATION_REF_PRIORITY:
            if values.get(key):
                ref_type = label
                ref_value = values.get(key, "")
                break
        if not ref_type and values.get("Chainage"):
            ref_type = "Chainage"
            ref_value = values.get("Chainage", "")
        return ref_type, ref_value, values
    return "", "", {}


def _apply_station_reference(track_app):
    ref_type, ref_value, values = _entry_values_from_track_app(track_app)
    track_app.logger.set_reference(ref_type, ref_value)
    # Preserve Station No and Station Code as distinct saved Data Entry
    # fields; they must never be derived from one another in survey CSVs.
    track_app.logger._station_values = {
        key: str(value).strip() for key, value in values.items()
    }
    station_no = values.get("Station No", "").strip()
    station_code = values.get("Station Code", "").strip()
    track_app.logger.set_station(station_no or station_code)
    if hasattr(track_app, "dash"):
        track_app.dash.set_station_no(station_no)


def _runtime_save_entry(self):
    app = self.window()
    if not hasattr(app, "logger"):
        return
    if hasattr(app, "entry"):
        _, _, values = _extract_station_reference(app.entry)
        app._runtime_saved_entry_values = values
    _apply_station_reference(app)
    if hasattr(self, "_runtime_save_btn"):
        self._runtime_save_btn.setText("DATA ENTRY SAVED")
        gui_app.QTimer.singleShot(1800, lambda: self._runtime_save_btn.setText("SAVE DATA ENTRY"))


def _clear_data_entry_after_recording(track_app):
    """Require fresh Data Entry values for every new survey recording."""
    track_app._runtime_saved_entry_values = {}
    logger = getattr(track_app, "logger", None)
    if logger is not None:
        logger._station_values = {}
        logger.set_reference("", "")
        logger.set_station("")
    entry = getattr(track_app, "entry", None)
    if entry is None:
        return
    for panel_name in ("_station_params", "_feature_panel"):
        panel = getattr(entry, panel_name, None)
        for field in getattr(panel, "_fields", {}).values():
            field.set_value("")


def _runtime_tune_station_params(data_entry_page):
    station = getattr(data_entry_page, "_station_params", None)
    if station is None:
        return

    label_style = (
        "color:#5B6575; font-size:10.5pt; font-weight:700;"
        " background:transparent; border:none;"
    )
    field_empty = (
        "QPushButton { background:#F8FAFB; border:1px solid #C8D0DA; border-radius:8px;"
        " padding:0 10px; color:#94A3B8; font-size:10.5pt; text-align:left; }"
        "QPushButton:hover { background:#FFFFFF; border-color:#1565C0; }"
        "QPushButton:pressed { background:#EAF3FF; }"
    )
    field_filled = (
        "QPushButton { background:#F8FAFB; border:1px solid #C8D0DA; border-radius:8px;"
        " padding:0 10px; color:#1A2332; font-size:10.5pt; text-align:left; }"
        "QPushButton:hover { background:#FFFFFF; border-color:#1565C0; }"
        "QPushButton:pressed { background:#EAF3FF; }"
    )

    for row_layout in station.findChildren(gui_app.QHBoxLayout):
        if row_layout.count() < 2:
            continue
        label = row_layout.itemAt(0).widget()
        field = row_layout.itemAt(1).widget()
        if not isinstance(label, gui_app.QLabel):
            continue
        if not isinstance(field, gui_app.QPushButton):
            continue

        row_layout.setSpacing(10)
        label.setFixedWidth(108)
        label.setMinimumHeight(36)
        label.setWordWrap(True)
        label.setStyleSheet(label_style)
        field.setFixedHeight(32)
        current_text = field.text().strip()
        is_empty = current_text in {"", "Tap to enter", "Official name", "Designation"}
        field.setStyleSheet(field_empty if is_empty else field_filled)


def patched_data_entry_init(original_init):
    def wrapper(self):
        original_init(self)
        _runtime_tune_station_params(self)
        feature_panel = getattr(self, "_feature_panel", None)
        if feature_panel is not None:
            for field in getattr(feature_panel, "_fields", {}).values():
                field.setFixedHeight(32)
        root = self.layout()
        if root is None or root.count() < 3:
            return
        bottom_w = root.itemAt(2).widget()
        if bottom_w is None or bottom_w.layout() is None:
            return
        bottom_w.setFixedHeight(88)
        bottom_l = bottom_w.layout()
        back_btn = None
        for btn in self.findChildren(gui_app.QPushButton):
            if "BACK" in btn.text():
                back_btn = btn
                break
        btn_style = (
            f"QPushButton{{"
            f" background:{gui_app.CYAN_LT}; border:2px solid {gui_app.CYAN};"
            f" border-radius:8px; color:{gui_app.CYAN};"
            f" font-family:'Inter','DM Sans','Liberation Sans',sans-serif;"
            f" font-size:15pt; font-weight:bold; padding:0px 26px;}}"
            f"QPushButton:pressed{{"
            f" background:{gui_app.CYAN}; color:#FFFFFF; border:2px solid {gui_app.CYAN};}}"
        )
        if back_btn is not None:
            back_btn.setFixedHeight(72)
            back_btn.setMinimumWidth(220)
            back_btn.setStyleSheet(btn_style)
        save_btn = gui_app.QPushButton("SAVE DATA ENTRY")
        save_btn.setFixedHeight(72)
        save_btn.setMinimumWidth(320)
        save_btn.setStyleSheet(
            f"QPushButton{{"
            f" background:{gui_app.NEON_LT}; border:2px solid {gui_app.NEON};"
            f" border-radius:8px; color:{gui_app.NEON};"
            f" font-family:'Inter','DM Sans','Liberation Sans',sans-serif;"
            f" font-size:15pt; font-weight:bold; padding:0px 26px;}}"
            f"QPushButton:pressed{{"
            f" background:{gui_app.NEON}; color:#FFFFFF; border:2px solid {gui_app.NEON};}}"
        )
        save_btn.clicked.connect(lambda: _runtime_save_entry(self))
        insert_at = max(0, bottom_l.count() - 1)
        bottom_l.insertWidget(insert_at, save_btn)
        self._runtime_save_btn = save_btn
    return wrapper


class RuntimeLaserCalibrationPanel(gui_app.QWidget):
    saved = gui_app.pyqtSignal(str, dict)
    sig_track_mode = gui_app.pyqtSignal(str)

    def __init__(self, cfg, sensor):
        super().__init__()
        self._cfg = cfg
        self._sensor = sensor
        self._capture_active = False
        self._capture_point = None
        self._captured_point = None
        root = gui_app.QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 22)
        root.setSpacing(14)

        self._track_selector = gui_app.TrackModeSelector(
            gui_app.gauge_limits_for_mode(cfg)[0], compact=False
        )
        self._track_selector.mode_changed.connect(self._on_mode_changed)
        root.addWidget(self._track_selector)

        title = gui_app.QLabel("TRACK GAUGE LASER CALIBRATION")
        title.setStyleSheet("color:#1565C0; font-size:17pt; font-weight:700;")
        root.addWidget(title)
        instructions = gui_app.QLabel(
            "Position the laser target at MAX distance (237.4 mm). "
            "Capture MAX reference, then click SAVE CALIBRATION."
        )
        instructions.setWordWrap(True)
        instructions.setStyleSheet("color:#5B6575; font-size:11pt;")
        root.addWidget(instructions)

        refs = gui_app.QLabel(
            "Reference mapping: MAX → 237.4 mm"
        )
        refs.setStyleSheet("color:#1A2332; font-size:11pt; font-weight:600;")
        root.addWidget(refs)

        self._live_label = gui_app.QLabel("Reading laser ADC…")
        self._live_label.setWordWrap(True)
        self._live_label.setStyleSheet(
            "background:#F8FAFB; border:1px solid #DDE3EA; border-radius:8px;"
            " padding:12px; color:#1A2332; font-size:12pt;"
        )
        root.addWidget(self._live_label)

        buttons = gui_app.QGridLayout()
        self._max_button = gui_app.QPushButton("CAPTURE MAX (237.4 mm)")
        self._cancel_button = gui_app.QPushButton("CANCEL")
        self._save_button = gui_app.QPushButton("SAVE CALIBRATION")
        for button in (
            self._max_button, self._cancel_button, self._save_button,
        ):
            button.setMinimumHeight(52)
        buttons.addWidget(self._max_button, 0, 0, 1, 2)
        buttons.addWidget(self._save_button, 1, 0)
        buttons.addWidget(self._cancel_button, 1, 1)
        self._set_capture_button_style(self._max_button, "idle")
        self._set_capture_button_style(self._cancel_button, "cancel")
        self._set_capture_button_style(self._save_button, "disabled")
        root.addLayout(buttons)

        self._status_label = gui_app.QLabel("")
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet("color:#5B6575; font-size:10.5pt;")
        root.addWidget(self._status_label)
        root.addStretch(1)

        self._max_button.clicked.connect(lambda: self._start_capture("max"))
        self._cancel_button.clicked.connect(self._cancel_capture)
        self._save_button.clicked.connect(self._save_calibration)
        self._capture_timer = gui_app.QTimer(self)
        self._capture_timer.setInterval(LASER_CAL_SAMPLE_INTERVAL_MS)
        self._capture_timer.timeout.connect(self._capture_sample)
        self._refresh_timer = gui_app.QTimer(self)
        self._refresh_timer.setInterval(500)
        self._refresh_timer.timeout.connect(self._refresh_readout)
        self._refresh_timer.start()

        state = _laser_calibration_state()
        cfg.setdefault("adc", {})["calibrated"] = state["calibrated"]
        self._captured_refs = {}
        if state["references"] is not None:
            refs_dict = state["references"]
            if "raw_at_max" in refs_dict and refs_dict["raw_at_max"] is not None:
                value = refs_dict["raw_at_max"]
                self._captured_refs["max"] = {
                    "point": "max",
                    "measured_mean_raw": value,
                    "sample_count": LASER_CAL_SAMPLES,
                    "sample_min_raw": round(value),
                    "sample_max_raw": round(value),
                }
        if state["calibrated"]:
            cfg["adc"]["factor"] = state["factor"]
            self._status_label.setText(
                f"MAX calibration loaded from " + str(LASER_CAL_FILE)
                if state["references"] is not None else
                f"Calibration loaded: {state['factor']:.5f}. Capture MAX (237.4 mm) to update."
            )
        else:
            self._status_label.setText(
                "Capture MAX (237.4 mm) before saving calibration."
            )
        self._update_capture_buttons()
        self._refresh_readout()

    @staticmethod
    def _set_capture_button_style(button, state):
        styles = {
            "idle": (
                "QPushButton{background:#E3EEFA; border:1px solid #1565C0;"
                "border-radius:8px; color:#1565C0; font-size:11pt; font-weight:700;}"
                "QPushButton:pressed{background:#1565C0; color:#FFFFFF;}"
            ),
            "active": (
                "QPushButton{background:#1B8A4C; border:2px solid #126B39;"
                "border-radius:8px; color:#FFFFFF; font-size:11pt; font-weight:700;}"
            ),
            "saved": (
                "QPushButton{background:#E6F4EE; border:2px solid #1B8A4C;"
                "border-radius:8px; color:#126B39; font-size:11pt; font-weight:700;}"
            ),
            "disabled": (
                "QPushButton{background:#EEF1F5; border:1px solid #C8D0DA;"
                "border-radius:8px; color:#7B8492; font-size:11pt; font-weight:700;}"
            ),
            "cancel": (
                "QPushButton{background:#FFF3E0; border:1px solid #C06000;"
                "border-radius:8px; color:#9A4D00; font-size:11pt; font-weight:700;}"
                "QPushButton:pressed{background:#C06000; color:#FFFFFF;}"
            ),
        }
        button.setStyleSheet(styles[state])

    def _update_capture_buttons(self, progress=0):
        names = {
            "max": "MAX (237.4 mm)",
        }
        buttons = {
            "max": self._max_button,
        }
        for point, button in buttons.items():
            if self._capture_active and point == self._capture_point:
                button.setText(f"CAPTURING {names[point]}  {progress}/{LASER_CAL_SAMPLES}")
                button.setEnabled(False)
                self._set_capture_button_style(button, "active")
            elif self._capture_active:
                button.setText(f"CAPTURE {names[point]}")
                button.setEnabled(False)
                self._set_capture_button_style(button, "disabled")
            elif point in self._captured_refs:
                button.setText(f"✓  {names[point]} CAPTURED")
                button.setEnabled(True)
                self._set_capture_button_style(button, "saved")
            else:
                button.setText(f"CAPTURE {names[point]}")
                button.setEnabled(True)
                self._set_capture_button_style(button, "idle")
        ready = ("max" in self._captured_refs) and not self._capture_active
        self._save_button.setEnabled(ready)
        if ready:
            self._save_button.setText("SAVE CALIBRATION")
        self._set_capture_button_style(self._save_button, "saved" if ready else "disabled")

    def _start_capture(self, point):
        try:
            self._sensor.begin_laser_calibration(point)
        except Exception as exc:
            self._status_label.setText(f"Cannot start calibration: {exc}")
            return
        self._captured_refs.pop(point, None)
        self._capture_active = True
        self._capture_point = point
        self._update_capture_buttons()
        self._status_label.setText(
            f"Capturing {LASER_CAL_SAMPLES} samples at the {point} reference point…"
        )
        self._capture_timer.start()

    def _cancel_capture(self):
        self._capture_timer.stop()
        self._capture_active = False
        self._sensor.cancel_laser_calibration()
        self._capture_point = None
        self._update_capture_buttons()
        self._status_label.setText("Capture cancelled; staged references were kept.")

    def _capture_sample(self):
        if not self._capture_active:
            return
        try:
            count = self._sensor.sample_laser_calibration()
            self._update_capture_buttons(count)
            self._status_label.setText(
                f"Capturing {self._capture_point} reference: {count}/{LASER_CAL_SAMPLES} samples"
            )
            if count == LASER_CAL_SAMPLES:
                self._capture_timer.stop()
                point = self._capture_point
                result = self._sensor.finish_laser_calibration()
                self._captured_refs[point] = result
                self._capture_active = False
                self._capture_point = None
                self._update_capture_buttons()
                self._status_label.setText(
                    f"Captured {point}: mean raw "
                    f"{result['measured_mean_raw']:.1f}, spread "
                    f"{result['sample_max_raw'] - result['sample_min_raw']}. "
                    f"{len(self._captured_refs)} reference point(s) captured."
                )
        except Exception as exc:
            self._capture_timer.stop()
            self._capture_active = False
            self._sensor.cancel_laser_calibration()
            self._capture_point = None
            self._update_capture_buttons()
            self._status_label.setText(f"Calibration failed: {exc}")
        finally:
            self._refresh_readout()

    def set_track_mode(self, mode):
        self._track_selector.set_mode(mode, emit_signal=False)

    def _on_mode_changed(self, mode):
        norm = gui_app.set_track_mode(self._cfg, mode)
        gui_app.save_cfg(self._cfg)
        self.sig_track_mode.emit(norm)

    def _save_calibration(self):
        try:
            result = self._sensor.save_laser_calibration(self._captured_refs)
            gui_app.set_track_mode(self._cfg, self._track_selector.mode())
            self._cfg.setdefault("adc", {}).update({
                "factor": result["cal_factor"],
                "calibrated": True,
            })
            gui_app.save_cfg(self._cfg)
        except Exception as exc:
            self._status_label.setText(f"Calibration save failed: {exc}")
            return
        self._status_label.setText(
            "Saved two-point calibration. The sensor service will reload it automatically."
        )
        self.saved.emit("adc", self._cfg["adc"])

    def _refresh_readout(self):
        # Avoid polling /sys/bus/iio/.../in_voltage0_raw while the calibration tab
        # is hidden; concurrent sysfs ADC reads with sensor_service can deadlock
        # the AM335x tiadc driver in am335x_tsc_se_set_once().
        if not self.isVisible():
            return
        try:
            result = self._sensor.laser_gauge_readout()
        except Exception as exc:
            self._live_label.setText(f"Laser readout unavailable: {exc}")
            return
        state = "calibrated" if result["calibrated"] else "uncalibrated"
        calibration_label = (
            "Single-point MAX (237.4 mm)"
            if result.get("calibration_type") in ("single_point", "two_point")
            else f"Factor: {result['factor']:.5f}"
        )
        self._live_label.setText(
            f"Live ADC raw: {result['raw']}    Corrected raw: "
            f"{result['corrected_raw']:.1f}    {calibration_label}\n"
            f"Predicted gauge readout: {result['gauge_mm']:.1f} mm ({state})"
        )


def patched_calibration_page_init(original_init):
    def wrapper(self, cfg, sensor=None):
        original_init(self, cfg, sensor)
        if sensor is not None and self._stack.count() > 0:
            scroll_area = self._stack.widget(0)
            if isinstance(scroll_area, gui_app.QScrollArea):
                panel = RuntimeLaserCalibrationPanel(cfg, sensor)
                panel.saved.connect(self._on_saved)
                panel.sig_track_mode.connect(self.sig_track_mode.emit)
                scroll_area.setWidget(panel)
                if cfg.get("adc", {}).get("calibrated", False):
                    self._btns[0][0].setText("✓  " + self._btns[0][1])
        for sc in self.findChildren(gui_app.QScrollArea):
            sc.setStyleSheet(
                "QScrollArea{ border:none; background:#FFFFFF; }"
                "QScrollBar:vertical{ background:#ECEFF4; width:42px; }"
                "QScrollBar::handle:vertical{ background:#C8D0DA; border-radius:21px; min-height:56px; }"
                "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical{ height:0; }"
            )
        for btn in self.findChildren(gui_app.QPushButton):
            txt = btn.text().encode("ascii", "replace").decode("ascii")
            if "BACK" in txt:
                btn.setFixedHeight(72)
                btn.setMinimumWidth(220)
                btn.setStyleSheet(
                    f"QPushButton{{"
                    f" background:{gui_app.CYAN_LT}; border:2px solid {gui_app.CYAN};"
                    f" border-radius:8px; color:{gui_app.CYAN};"
                    f" font-family:'Inter','DM Sans','Liberation Sans',sans-serif;"
                    f" font-size:15pt; font-weight:bold; padding:0px 26px;}}"
                    f"QPushButton:pressed{{"
                    f" background:{gui_app.CYAN}; color:#FFFFFF; border:2px solid {gui_app.CYAN};}}"
                )
                break
    return wrapper


class RuntimePopupKeyboardDialog(gui_app.QDialog):
    def __init__(self, field_title="Enter Value", current="", parent=None):
        super().__init__(parent)
        self.setWindowTitle(field_title)
        self.setModal(True)
        self.setWindowFlags(gui_app.Qt.Dialog | gui_app.Qt.FramelessWindowHint)
        self.setStyleSheet("QDialog { background:#FFFFFF; border:2px solid #1565C0; border-radius:18px; }")

        screen = gui_app.QApplication.primaryScreen()
        if screen is not None:
            geom = screen.availableGeometry()
            target_w = int(geom.width() * 0.84)
            target_h = int(geom.height() * 0.72)
            self.setGeometry(
                geom.x() + (geom.width() - target_w) // 2,
                geom.y() + (geom.height() - target_h) // 2,
                target_w,
                target_h,
            )
        else:
            self.resize(960, 520)

        self._buf = current or ""
        self._result = None

        root = gui_app.QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(8)
        inner_w = max(480, self.width() - 36)
        key_gap = 6
        alpha_key_w = max(48, min(76, (inner_w - (9 * key_gap) - 80) // 10))
        alpha_key_h = max(42, min(58, int((self.height() - 180) / 6)))
        special_key_w = alpha_key_w
        space_key_w = max(160, alpha_key_w * 3)
        action_h = max(46, alpha_key_h)

        hdr = gui_app.QHBoxLayout()
        title = gui_app.QLabel(field_title.upper())
        title.setStyleSheet(
            f"color:{gui_app.CYAN}; font-size:14pt; font-weight:bold; background:transparent;"
        )
        self._disp = gui_app.QLabel(self._buf or "-")
        self._disp.setAlignment(gui_app.Qt.AlignRight | gui_app.Qt.AlignVCenter)
        self._disp.setMinimumHeight(54)
        self._disp.setStyleSheet(
            f"background:#F8FAFB; border:2px solid {gui_app.CYAN}; border-radius:12px;"
            f" color:{gui_app.CYAN}; font-size:16pt; font-family:'Courier New';"
            f" padding-right:10px; font-weight:bold;"
        )
        hdr.addWidget(title, 0)
        hdr.addSpacing(20)
        hdr.addWidget(self._disp, 1)
        root.addLayout(hdr)

        key_rows = ["1234567890", "QWERTYUIOP", "ASDFGHJKL", "ZXCVBNM"]
        key_style = (
            "QPushButton { background:#F8FAFB; border:2px solid #D8E1EB;"
            " border-radius:8px; color:#334155; font-size:14pt; font-weight:700; }"
            "QPushButton:hover { background:#FFFFFF; border-color:#1565C0; }"
            "QPushButton:pressed { background:#EAF3FF; }"
        )
        for row_idx, row_str in enumerate(key_rows):
            row = gui_app.QHBoxLayout()
            row.setSpacing(key_gap)
            if row_idx == 2:
                row.addSpacing(alpha_key_w // 3)
            elif row_idx == 3:
                row.addSpacing((alpha_key_w * 2) // 3)
            for ch in row_str:
                btn = gui_app.QPushButton(ch)
                btn.setFixedSize(alpha_key_w, alpha_key_h)
                btn.setStyleSheet(key_style)
                btn.clicked.connect(lambda _, v=ch: self._char(v))
                row.addWidget(btn)
            row.addStretch()
            root.addLayout(row)

        special = gui_app.QHBoxLayout()
        special.setSpacing(key_gap)
        for ch, lbl, width in [
            (" ", "SPACE", space_key_w),
            ("-", "-", special_key_w),
            (".", ".", special_key_w),
            ("/", "/", special_key_w),
            ("@", "@", special_key_w),
            ("_", "_", special_key_w),
            ("#", "#", special_key_w),
            ("$", "$", special_key_w),
            ("*", "*", special_key_w),
            ("!", "!", special_key_w),
        ]:
            btn = gui_app.QPushButton(lbl)
            btn.setFixedSize(width, alpha_key_h)
            btn.setStyleSheet(key_style)
            btn.clicked.connect(lambda _, v=ch: self._char(v))
            special.addWidget(btn)
        special.addStretch()
        root.addLayout(special)

        actions = gui_app.QHBoxLayout()
        actions.setSpacing(12)
        for txt, fn, style, flex in [
            ("BACK", self._backspace, "QPushButton { background:#F8FAFB; border:2px solid #D8E1EB; border-radius:8px; color:#5B6575; font-size:13pt; font-weight:700; }", 1),
            ("CLEAR", self._clear, "QPushButton { background:#F8FAFB; border:2px solid #D8E1EB; border-radius:8px; color:#5B6575; font-size:13pt; font-weight:700; }", 1),
            ("CANCEL", self.reject, f"QPushButton {{ background:#FFEBEE; border:2px solid {gui_app.RED}; border-radius:8px; color:{gui_app.RED}; font-size:13pt; font-weight:700; }}", 1),
            ("DONE", self._confirm, f"QPushButton {{ background:{gui_app.CYAN}; border:2px solid {gui_app.CYAN}; border-radius:8px; color:#FFFFFF; font-size:13pt; font-weight:700; }}", 2),
        ]:
            btn = gui_app.QPushButton(txt)
            btn.setFixedHeight(action_h)
            btn.setStyleSheet(style)
            btn.clicked.connect(fn)
            actions.addWidget(btn, flex)
        root.addLayout(actions)

    def _char(self, ch):
        self._buf += ch
        self._disp.setText(self._buf or "-")

    def _backspace(self):
        self._buf = self._buf[:-1]
        self._disp.setText(self._buf or "-")

    def _clear(self):
        self._buf = ""
        self._disp.setText("-")

    def _confirm(self):
        self._result = self._buf
        self.accept()

    def get_value(self):
        return self._result


class RuntimeNumpadDialog(gui_app.QDialog):
    def __init__(self, title, current_val="0", decimals=1, min_val=None, max_val=None, unit="", parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self.setStyleSheet(gui_app.SS + "QDialog{background:#0e0e0e;}")

        screen = gui_app.QApplication.primaryScreen()
        if screen is not None:
            geom = screen.availableGeometry()
            self.resize(int(geom.width() * 0.94), int(geom.height() * 0.88))
            self.move(
                geom.x() + (geom.width() - self.width()) // 2,
                geom.y() + (geom.height() - self.height()) // 2,
            )
        else:
            self.resize(900, 760)

        self._dec = decimals
        self._min = min_val
        self._max = max_val
        self._unit = unit
        self._buf = str(current_val).strip()
        self._result = None

        root = gui_app.QVBoxLayout(self)
        root.setContentsMargins(22, 20, 22, 20)
        root.setSpacing(14)

        t = gui_app.QLabel(title.upper())
        t.setAlignment(gui_app.Qt.AlignCenter)
        t.setStyleSheet(f"color:{gui_app.CYAN}; font-size:18pt; font-weight:bold;")
        root.addWidget(t)

        self._disp = gui_app.QLabel()
        self._disp.setAlignment(gui_app.Qt.AlignRight | gui_app.Qt.AlignVCenter)
        self._disp.setFixedHeight(96)
        self._disp.setStyleSheet(
            f"background:#060606; border:2px solid {gui_app.CYAN}88; border-radius:12px;"
            f" color:{gui_app.CYAN}; font-size:30pt; font-family:'Courier New';"
            f" padding-right:18px; font-weight:bold;"
        )
        root.addWidget(self._disp)

        grid = gui_app.QGridLayout()
        grid.setSpacing(14)
        rows = [("7", "8", "9"), ("4", "5", "6"), ("1", "2", "3"), (".", "0", "DEL")]
        for r, trio in enumerate(rows):
            for c, lbl in enumerate(trio):
                name = "NO" if lbl == "." else "ND" if lbl == "DEL" else "NK"
                btn = gui_app._btn(lbl, name, 96, 160)
                if lbl == "DEL":
                    btn.clicked.connect(self._del)
                elif lbl == ".":
                    btn.clicked.connect(lambda _, ch=".": self._press(ch))
                    btn.setEnabled(decimals > 0)
                else:
                    btn.clicked.connect(lambda _, ch=lbl: self._press(ch))
                grid.addWidget(btn, r, c)

        pm = gui_app._btn("+/-", "NO", 96, 160)
        pm.clicked.connect(self._sign)
        clr = gui_app._btn("CLR", "NO", 96, 160)
        clr.clicked.connect(self._clear)
        ok = gui_app._btn("OK", "NOK", 96, 160)
        ok.clicked.connect(self._confirm)
        grid.addWidget(pm, 4, 0)
        grid.addWidget(clr, 4, 1)
        grid.addWidget(ok, 4, 2)
        root.addLayout(grid)

        cnc = gui_app._btn("CANCEL", "BR", 72)
        cnc.clicked.connect(self.reject)
        root.addWidget(cnc)
        self._refresh()

    def _press(self, ch):
        if ch == "." and "." in self._buf:
            return
        if "." in self._buf and ch != ".":
            after_dot = self._buf.split(".")[1]
            if len(after_dot) >= self._dec:
                return
        stripped = self._buf.lstrip("-")
        if stripped in ("0", "") and ch != ".":
            self._buf = ("-" if self._buf.startswith("-") else "") + ch
        else:
            self._buf += ch
        self._refresh()

    def _del(self):
        self._buf = self._buf[:-1] if len(self._buf) > 1 else "0"
        if self._buf == "-":
            self._buf = "0"
        self._refresh()

    def _clear(self):
        self._buf = "0"
        self._refresh()

    def _sign(self):
        if self._buf.startswith("-"):
            self._buf = self._buf[1:]
        elif self._buf not in ("0", ""):
            self._buf = "-" + self._buf
        self._refresh()

    def _refresh(self):
        suf = f"  {self._unit}" if self._unit else ""
        self._disp.setText((self._buf or "0") + suf)

    def _confirm(self):
        try:
            v = float(self._buf)
        except ValueError:
            v = 0.0
        if self._min is not None:
            v = max(float(self._min), v)
        if self._max is not None:
            v = min(float(self._max), v)
        self._result = v
        self.accept()

    def get_value(self):
        return self._result


def _position_topbar_close_button(track_app):
    if not hasattr(track_app, "_runtime_topbar_close_btn") or not hasattr(track_app, "topbar"):
        return
    topbar_h = track_app.topbar.height()
    btn = track_app._runtime_topbar_close_btn
    btn.move(150, max(8, (topbar_h - btn.height()) // 2))


def runtime_on_fault(self, message):
    """Clear the top-bar sensor alarm as soon as the sensor thread recovers."""
    self.topbar.push_error(f"Sensor: {message}" if message else "")


def _request_safe_shutdown(track_app):
    answer = gui_app.QMessageBox.question(
        track_app,
        "Shutdown system",
        "Safely shut down the BBB?\n\n"
        "Any active recording will be stopped and saved before shutdown. "
        "Switch off external power only after the screen turns off.",
        gui_app.QMessageBox.Yes | gui_app.QMessageBox.No,
        gui_app.QMessageBox.No,
    )
    if answer != gui_app.QMessageBox.Yes:
        return

    # Stop through the normal recording path so the active CSV is flushed and
    # the cloud retry queue remains safely persisted on storage.
    if getattr(track_app.dash, "_running", False):
        track_app.dash._do_toggle()
    elif getattr(track_app.sensor, "active", False):
        track_app.sensor.active = False
        track_app.logger.stop()

    button = getattr(track_app, "_shutdown_button", None)
    if button is not None:
        button.setEnabled(False)
        button.setText("SHUTTING DOWN...")
    try:
        subprocess.Popen(
            ["sudo", "-n", "shutdown", "-h", "now"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError:
        if button is not None:
            button.setEnabled(True)
            button.setText("⏻  SHUTDOWN")
        gui_app.QMessageBox.warning(track_app, "Shutdown system", "Could not start safe shutdown.")


def _add_shutdown_button(track_app):
    """Place the system power control at the bottom-right of the dashboard."""
    if getattr(track_app, "_shutdown_button", None) is not None:
        return
    dashboard_layout = track_app.dash.layout()
    if dashboard_layout is None or dashboard_layout.count() == 0:
        return
    footer = dashboard_layout.itemAt(dashboard_layout.count() - 1).widget()
    if footer is None or footer.layout() is None:
        return
    button = gui_app.QPushButton("⏻  SHUTDOWN")
    button.setObjectName("SafeShutdown")
    button.setFixedHeight(58)
    button.setMinimumWidth(142)
    button.setStyleSheet(
        f"QPushButton{{background:#FFEBEE; border:2px solid {gui_app.RED}; border-radius:8px;"
        f"color:{gui_app.RED}; font-size:11pt; font-weight:bold; padding:0 12px;}}"
        f"QPushButton:pressed{{background:{gui_app.RED}; color:#FFFFFF;}}"
        "QPushButton:disabled{background:#EEF0F3; border-color:#C8D0DA; color:#8A94A6;}"
    )
    button.clicked.connect(lambda: _request_safe_shutdown(track_app))
    # The dashboard footer ends with a stretch, so this is anchored right.
    footer.layout().addWidget(button)
    track_app._shutdown_button = button


def _cloud_dialog(self):
    """Use one dialog for uploading, retry prompts, and final results."""
    box = getattr(self, "_cloud_dialog_box", None)
    if box is None:
        box = gui_app.QMessageBox(self)
        box.setWindowTitle("Cloud upload")
        box.setModal(False)
        self._cloud_dialog_box = box
    return box


def _clear_cloud_dialog_buttons(box):
    for button in box.buttons():
        box.removeButton(button)
        # Do not delete a button synchronously: it may be the button whose
        # clicked signal is currently dispatching the retry action.
        button.deleteLater()
    box.setStandardButtons(gui_app.QMessageBox.NoButton)


def _close_cloud_dialog(self, box):
    if getattr(self, "_cloud_dialog_box", None) is box:
        box.close()


def _show_cloud_progress(self, text: str):
    box = _cloud_dialog(self)
    _clear_cloud_dialog_buttons(box)
    box.setIcon(gui_app.QMessageBox.Information)
    box.setText(text)
    box.setInformativeText("Please wait. The CSV remains safely stored on the BBB if upload cannot complete.")
    box.show()
    box.raise_()
    box.activateWindow()
    return box


def _show_cloud_result(self, ok, message, notify=True):
    box = _cloud_dialog(self)
    _clear_cloud_dialog_buttons(box)
    if not notify:
        _close_cloud_dialog(self, box)
        return
    box.setIcon(gui_app.QMessageBox.Information if ok else gui_app.QMessageBox.Warning)
    box.setText("Cloud upload successful" if ok else "Cloud upload queued")
    box.setInformativeText(message)
    box.show()
    box.raise_()
    if ok:
        acknowledge = box.addButton("OK", gui_app.QMessageBox.ActionRole)
        acknowledge.clicked.connect(lambda: _close_cloud_dialog(self, box))
    else:
        close = box.addButton("Close", gui_app.QMessageBox.ActionRole)
        close.clicked.connect(lambda: _close_cloud_dialog(self, box))


def _cloud_done(self, ok, message, notify=True):
    _show_cloud_result(self, ok, message, notify=notify)


def _queue_retry_due(self):
    if getattr(self.sensor, "active", False) or getattr(self, "_cloud_retry_paused", False):
        return
    if getattr(self, "_queue_retry_thread", None) and self._queue_retry_thread.isRunning():
        return
    queue = _prune_empty_queued_csvs()
    if not queue:
        return
    box = _cloud_dialog(self)
    _clear_cloud_dialog_buttons(box)
    box.setIcon(gui_app.QMessageBox.Question)
    box.setText(f"{len(queue)} survey file(s) are waiting for cloud upload.")
    box.setInformativeText("Network and VPN are available. Retry the oldest queued file now?")
    retry = box.addButton("Retry now", gui_app.QMessageBox.ActionRole)
    stop = box.addButton("Stop automatic retries", gui_app.QMessageBox.ActionRole)
    # Let QMessageBox finish processing the touch/click before reusing it for
    # progress.  Closing/reconfiguring it inside the click stack can terminate
    # the X session on this PyQt5/BBB combination.
    retry.clicked.connect(lambda: gui_app.QTimer.singleShot(
        0, lambda: _queue_retry_choice(self, True, queue[0], box)
    ))
    stop.clicked.connect(lambda: gui_app.QTimer.singleShot(
        0, lambda: _queue_retry_choice(self, False, queue[0], box)
    ))
    box.show()
    box.raise_()
    box.activateWindow()


def _queue_retry_choice(self, retry, first_path, box):
    # Always dismiss the prompt before either retrying or pausing.
    _close_cloud_dialog(self, box)
    if not retry:
        self._cloud_retry_paused = True
        _write_cloud_status(
            False,
            "Automatic queued cloud retries paused by operator; files remain saved locally.",
            first_path, queued=True, state="retry_paused",
        )
        return
    self._cloud_retry_paused = False
    _write_cloud_status(
        False,
        "Operator started queued cloud retry.",
        first_path, queued=True, state="retrying",
    )
    # Use the same well-tested upload worker as a just-completed survey.
    # The old separate queue worker was the only code path able to recreate
    # the active message box while its touch callback was still unwinding.
    _push_csv_to_cloud(self, first_path, notify=True, queued_retry=True)


def _queue_retry_done(self, uploaded, remaining, message):
    if uploaded:
        suffix = f" {remaining} file(s) remain queued." if remaining else " All queued files are uploaded."
        _show_cloud_result(self, True, message + suffix)
    else:
        _show_cloud_result(self, False, message + " Files remain saved locally for a later retry.")


def _push_csv_to_cloud(self, csv_path, wait=False, notify=True, queued_retry=False):
    if not csv_path or not CLOUD_URL:
        return
    if getattr(self, "_cloud_thread", None) and self._cloud_thread.isRunning():
        _queue_csv(csv_path)
        return
    if notify:
        _show_cloud_progress(self, "Uploading Survey File to Cloud...")
    self._cloud_thread = CloudPushThread(csv_path, self, queued_retry=queued_retry)
    self._cloud_ui_bridge = CloudPushUiBridge(self, notify)
    self._cloud_thread.progress.connect(self._cloud_ui_bridge.on_progress)
    self._cloud_thread.done.connect(self._cloud_ui_bridge.on_done)
    self._cloud_thread.start()
    if wait:
        if not self._cloud_thread.wait(5000):
            _queue_csv(csv_path)


def _usb_export_done(self, returncode: int, detail: str):
    if returncode == 0:
        gui_app.QMessageBox.information(
            self,
            "USB export complete",
            detail + "\n\nNote: Open the password-protected .zip archive to access the survey .csv.",
        )
    elif returncode != 4:
        # Code 4 = no USB inserted; ignore silently so normal stop without USB is smooth.
        gui_app.QMessageBox.warning(self, "USB export", detail or "USB export failed.")


def _offer_usb_export(self, csv_path):
    """Automatically copy completed survey to inserted USB drive asynchronously on survey stop."""
    if not csv_path or not os.path.exists(csv_path):
        return
    if getattr(self, "_usb_export_thread", None) and self._usb_export_thread.isRunning():
        return
    helper = PROJECT_DIR / "tools" / "export_surveys_to_usb.py"
    cmd = [sys.executable, str(helper), "--file", csv_path]
    interval = self.cfg.get("reporting_interval_m", None)
    if interval is not None:
        cmd.extend(["--interval", str(interval)])
    self._usb_export_thread = UsbExportThread(
        cmd,
        self,
    )
    self._usb_export_thread.done.connect(
        lambda code, detail: _usb_export_done(self, code, detail)
    )
    self._usb_export_thread.start()


def optimized_on_toggle(self, running):
    self.sensor.active = running
    if hasattr(self, "net") and hasattr(self.net, "set_recording"):
        self.net.set_recording(running)
    if running:
        # A fresh survey must not be interrupted by a queued cloud retry.
        self._cloud_retry_paused = False
        if hasattr(self.dash, "_smpl_btn"):
            self.dash._smpl_btn.setEnabled(False)
            self.dash._smpl_btn.setToolTip("Sampling interval cannot be changed during measurement (RDSO Cl. 3.14)")
        # Data-entry values are optional, but must never be replaced with
        # invented defaults.  A saved UI value is used; otherwise its CSV
        # cell stays blank.
        if False:
            self.sensor.active = False
            gui_app.QMessageBox.warning(
                self,
                "Survey data entry required",
                "Open Survey Data Entry, fill the required survey details, and press SAVE DATA ENTRY before starting the survey.",
            )
            return
        self.logger.set_reference("", "")
        self.logger.set_station("")
        _apply_station_reference(self)
        self.sensor.reset()
        self.history = {k: [] for k in self.history}
        self.logger.start(self.cfg["csv_dir"], self.cfg.get("hl_sec", 30),
                          sampling_distance_m=self.cfg.get("sampling_distance_m", 0.25))
        if hasattr(self, "_check_storage_usage"):
            gui_app.QTimer.singleShot(200, self._check_storage_usage)
    else:
        if hasattr(self.dash, "_smpl_btn"):
            self.dash._smpl_btn.setEnabled(True)
            self.dash._smpl_btn.setToolTip("Select sampling & reporting intervals (RDSO Cl. 3.14)")
        self.sensor.reset()
        latest = getattr(self, "_latest_sensor_data", None) or {}
        zero_sample = {
            "gauge": 0.0,
            "cross": 0.0,
            "twist": 0.0,
            "dist": 0.0,
            "lat": 0.0,
            "lon": 0.0,
            "speed": 0.0,
            "scl_ok": latest.get("scl_ok", False),
            "encoder_ok": latest.get("encoder_ok", False),
            "raw_cross_mm": 0.0,
            "raw_twist_mm_m": 0.0,
            "raw_gauge_mm": 0.0,
            "raw_dist_m": 0.0,
            "ts": latest.get("ts", 0),
        }
        self._latest_sensor_data = zero_sample
        self._rendered_sensor_data = None
        self.dash.update_data(zero_sample)
        saved_path = self.logger.stop()
        self.dash.set_session(self.logger.count, False, saved_path or "")
        if hasattr(self, "csv_viewer"):
            self.csv_viewer.set_csv_dir(self.cfg["csv_dir"])
            self.csv_viewer.load_latest()
        _offer_usb_export(self, saved_path)
        _push_csv_to_cloud(self, saved_path, wait=False)
        _clear_data_entry_after_recording(self)


def runtime_close_event(self, event):
    try:
        self.sensor.active = False
        if hasattr(self, "_storage_timer"):
            self._storage_timer.stop()
        if hasattr(self, "logger"):
            saved_path = self.logger.stop()
            _push_csv_to_cloud(self, saved_path, wait=True, notify=False)
        if getattr(self, "_usb_export_thread", None) and self._usb_export_thread.isRunning():
            self._usb_export_thread.wait(3000)
        if hasattr(self, "sensor") and self.sensor.isRunning():
            self.sensor.stop()
            self.sensor.wait(3000)
        if hasattr(self, "net") and self.net.isRunning():
            self.net.stop()
            self.net.wait(3000)
    finally:
        event.accept()


def runtime_key_press(self, event):
    if event.key() == gui_app.Qt.Key_Q and (event.modifiers() & gui_app.Qt.ControlModifier):
        self.close()
        return
    if event.key() == gui_app.Qt.Key_Escape:
        if self.isFullScreen():
            self.showNormal()
            self.resize(gui_app.W, gui_app.H)
    gui_app.QWidget.keyPressEvent(self, event)


def runtime_resize_event(self, event):
    _position_topbar_close_button(self)
    gui_app.QWidget.resizeEvent(self, event)


def runtime_show_event(self, event):
    _position_topbar_close_button(self)
    gui_app.QWidget.showEvent(self, event)


def patched_trackapp_init(original_init):
    def wrapper(self):
        original_init(self)
        configure_permissible_limits(self.cfg)
        self._latest_sensor_data = None
        self._rendered_sensor_data = None
        self._rendered_session_state = None
        self._runtime_saved_entry_values = {}
        self.dash.update_data({"gauge": 0.0, "cross": 0.0, "twist": 0.0, "dist": 0.0})
        self.logger = BufferedCSVLogger()
        self.logger._track_app = self
        self.logger.sampling_distance_m = float(self.cfg.get("sampling_distance_m", 0.25))
        self.net.stop()
        self.net.wait(1000)
        self.net = RuntimeNetThread(self.cfg)
        self.net.status.connect(self._on_net)
        self.net.queue_retry_due.connect(lambda: _queue_retry_due(self))
        self._cloud_retry_paused = False
        self._cloud_dialog_box = None
        self._queue_retry_thread = None
        self.net.start()
        self._ui_refresh_timer = gui_app.QTimer(self)
        self._ui_refresh_timer.setInterval(UI_REFRESH_MS)
        self._ui_refresh_timer.timeout.connect(lambda: _refresh_latest_data(self))
        self._ui_refresh_timer.start()
        _add_shutdown_button(self)
        # railgui25 now provides its own left-aligned close control.  Retain
        # this fallback only for older GUI versions that do not have one.
        if hasattr(self, "topbar") and not hasattr(self.topbar, "sig_close_requested"):
            close_tb = gui_app.QPushButton("X", self.topbar)
            close_tb.setObjectName("BX")
            close_tb.setFixedSize(56, 42)
            close_tb.setStyleSheet(
                f"QPushButton{{background:#FFEBEE; border:2px solid {gui_app.RED}; border-radius:8px;"
                f" color:{gui_app.RED}; font-size:16pt; font-weight:bold;}}"
                f"QPushButton:pressed{{background:{gui_app.RED}; color:#FFFFFF;}}"
            )
            close_tb.clicked.connect(self.close)
            close_tb.raise_()
            close_tb.show()
            self._runtime_topbar_close_btn = close_tb
            _position_topbar_close_button(self)
    return wrapper


def apply_runtime_patches() -> None:
    sanitize_stylesheet()
    patch_qt_stylesheet_calls()
    gui_app.load_cfg = load_runtime_cfg
    gui_app.PopupKeyboardDialog = RuntimePopupKeyboardDialog
    gui_app.NumpadDialog = RuntimeNumpadDialog
    gui_app.InclinCal = RuntimeInclinCal
    gui_app._SENSORS = [
        ("adc", "Track Gauge", gui_app.CYAN, gui_app.ADCCal),
        ("incl", "Inclination", gui_app.AMBER, RuntimeInclinCal),
        ("encoder", "Track Distance", gui_app.NEON, gui_app.EncoderCal),
    ]
    gui_app.SensorThread = SharedMemorySensorThread
    gui_app.CSVLogger = BufferedCSVLogger
    gui_app.NetThread = RuntimeNetThread
    gui_app.HW_SIM = False
    gui_app.MetricCard.refresh = optimized_metric_refresh
    gui_app.DashboardPage.set_session = optimized_dash_session
    gui_app.DataEntryPage.push_sensor_data = optimized_entry_push
    gui_app.DataEntryPage.__init__ = patched_data_entry_init(gui_app.DataEntryPage.__init__)
    gui_app.CalibrationPage.__init__ = patched_calibration_page_init(gui_app.CalibrationPage.__init__)
    gui_app.TrackApp._apply_screen_geometry = safe_apply_screen_geometry
    gui_app.TrackApp._on_data = optimized_on_data
    gui_app.TrackApp._on_toggle = optimized_on_toggle
    gui_app.TrackApp._on_fault = runtime_on_fault
    gui_app.TrackApp.keyPressEvent = runtime_key_press
    gui_app.TrackApp.resizeEvent = runtime_resize_event
    gui_app.TrackApp.showEvent = runtime_show_event
    gui_app.TrackApp.closeEvent = runtime_close_event
    gui_app.TrackApp.__init__ = patched_trackapp_init(gui_app.TrackApp.__init__)


def run_gui() -> int:
    apply_runtime_patches()
    os.environ.setdefault("QT_XCB_GL_INTEGRATION", "none")
    os.environ.setdefault("LIBGL_ALWAYS_SOFTWARE", "1")
    if not os.environ.get("XDG_RUNTIME_DIR"):
        runtime_dir = Path("/tmp/runtime-root")
        runtime_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(runtime_dir, 0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(runtime_dir)
    return gui_app.main()


def run_diag(json_path: str = "") -> int:
    bridge = SharedMemoryBridge(gui_app.load_cfg())
    try:
        diag = bridge.diagnose()
        text = format_diag(diag)
        print(text)
        if json_path:
            Path(json_path).write_text(json.dumps(diag, indent=2))
        return 0
    finally:
        bridge.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--diag-only", action="store_true")
    parser.add_argument("--diag-json", default="")
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    if args.diag_only:
        raise SystemExit(run_diag(args.diag_json))
    raise SystemExit(run_gui())
