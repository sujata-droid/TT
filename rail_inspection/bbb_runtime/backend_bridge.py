#!/usr/bin/env python3
"""Shared-memory bridge for railgui25.py without modifying the original file."""

import json
import math
import math
import mmap
import os
import select
import socket
import statistics
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple


SHM_PATH = os.environ.get("RAIL_SENSOR_SHM", "/dev/shm/rail_sensor_shm")
SHM_MAGIC = 0x5241494C
SHM_VERSION = 1
SHM_STRUCT = __import__("struct").Struct("<IIIIqddddiBBBB")

# ── Curved-track cross-level calibration coefficients ─────────────────────────
# Derived from field calibration tests (North-Bound & South-Bound):
#   Reference CANT values (mm): 44.9, 59.5, 85.6, 94.8, 107.0  (NB positive)
#                               -45.65, -60.1, -86.6, -95.8, -107.9  (SB negative)
# Combined linear regression fit:  Actual_CANT = SCALE × Measured + OFFSET
# Residual error across all test points: ≤ ±0.6 mm
CURVE_CANT_SCALE  = 1.066565   # scale to correct sensor under-reading
CURVE_CANT_OFFSET = -0.221626  # mm additive offset after scaling

# ── Track Gauge calibration coefficients ──────────────────────────────────────
# Derived from field calibration tests (Reference 1670.0–1685.7 mm):
#   Actual_Gauge = GAUGE_CAL_SCALE × Measured_Gauge + GAUGE_CAL_OFFSET
# Reduces raw error (+1.1 to +3.9 mm) to ≤ ±0.5 mm on most points.
GAUGE_CAL_SCALE   = 1.151656
GAUGE_CAL_OFFSET  = -257.537175

DISPLAY_DECIMALS = 2
TWIST_DISPLAY_DECIMALS = 2
DISPLAY_HZ = 10
RAW_POLL_HZ = 50 

WARMUP_SECONDS = 2.0
DIAG_CAPTURE_SECONDS = 6.0
ZERO_CAPTURE_SECONDS = 2.0

GAUGE_AVG_TAPS = 1
DIST_AVG_TAPS = 1

GAUGE_DEADBAND_MM = 0.20
DIST_DEADBAND_M = 0.0

MOTION_CROSS_MM = 0.15
MOTION_TWIST_MM_M = 0.15
MOTION_GAUGE_MM = 0.10
MOTION_DIST_M = 0.05

GPSD_HOST = os.environ.get("RAIL_GPSD_HOST", "127.0.0.1")
GPSD_PORT = int(os.environ.get("RAIL_GPSD_PORT", "2947"))
GPS_STALE_SECONDS = float(os.environ.get("RAIL_GPS_STALE_SECONDS", "30"))
CAL_MIN_COUNTS = 500
CAL_FACTOR_MIN = 0.5
CAL_FACTOR_MAX = 2.5
INCL_CAL_FACTOR_MIN = 0.1
INCL_CAL_FACTOR_MAX = 5.0
INCL_CAL_MIN_REFERENCE_MM = 20.0


def encoder_distance_m(raw_counts: int, scale_mm_per_count: float, factor: float = 1.0) -> float:
    return int(raw_counts) * float(scale_mm_per_count) * float(factor) / 1000.0


def compute_encoder_factor(raw_counts: int, true_m: float, scale_mm_per_count: float) -> float:
    count_total = abs(int(raw_counts))
    if count_total < CAL_MIN_COUNTS:
        raise ValueError(
            f"Run too short ({count_total} counts). Move at least {CAL_MIN_COUNTS} "
            "counts (about 0.5 m); a 10 m run is better."
        )
    if not math.isfinite(float(true_m)) or true_m <= 0:
        raise ValueError("True distance must be greater than 0.")
    if not math.isfinite(float(scale_mm_per_count)) or scale_mm_per_count <= 0:
        raise ValueError("Encoder scale must be greater than 0.")
    factor = float(true_m) * 1000.0 / (count_total * float(scale_mm_per_count))
    if not CAL_FACTOR_MIN <= factor <= CAL_FACTOR_MAX:
        raise ValueError(
            f"Factor {factor:.4f} is outside {CAL_FACTOR_MIN}-{CAL_FACTOR_MAX}. "
            "Check the measured distance and that the wheel did not slip."
        )
    return factor


def compute_inclination_factor(raw_mm: float, offset_mm: float, reference_mm: float) -> float:
    raw_mm = float(raw_mm)
    offset_mm = float(offset_mm)
    reference_mm = float(reference_mm)
    if not all(math.isfinite(value) for value in (raw_mm, offset_mm, reference_mm)):
        raise ValueError("Inclination calibration values must be finite.")
    if abs(reference_mm) < INCL_CAL_MIN_REFERENCE_MM:
        raise ValueError(
            f"Use a known reference of at least {INCL_CAL_MIN_REFERENCE_MM:.0f} mm "
            "from zero for a reliable scale calibration."
        )
    measured_delta = raw_mm - offset_mm
    if abs(measured_delta) < 1.0:
        raise ValueError("Reference capture is too close to zero; check the fixture and sensor axis.")
    if measured_delta * reference_mm <= 0.0:
        raise ValueError(
            "Reference sign does not match the sensor reading. Check the reference sign "
            "and cross-axis orientation before saving."
        )
    factor = reference_mm / measured_delta
    if not INCL_CAL_FACTOR_MIN <= factor <= INCL_CAL_FACTOR_MAX:
        raise ValueError(
            f"Calculated factor {factor:.3f} is outside "
            f"{INCL_CAL_FACTOR_MIN:.1f}-{INCL_CAL_FACTOR_MAX:.1f}; "
            "check the known reference and sensor mounting."
        )
    return factor


def _rounded(value: float) -> float:
    return round(float(value), DISPLAY_DECIMALS)


def _rounded_dist(value: float) -> float:
    return round(float(value), 2)


def _rounded_twist(value: float) -> float:
    return round(float(value), TWIST_DISPLAY_DECIMALS)


def _stable_update(previous: float, candidate: float, deadband: float) -> float:
    if abs(candidate - previous) < deadband:
        return previous
    return candidate


def _queue_mean(values: Deque[float]) -> float:
    if not values:
        return 0.0
    return sum(values) / float(len(values))


def _nearest_twist_sample(
    samples: List[Tuple[float, float]], target_distance_m: float, tolerance_m: float
) -> Optional[Tuple[float, float]]:
    if not samples:
        return None
    sample = min(samples, key=lambda item: abs(item[0] - target_distance_m))
    if abs(sample[0] - target_distance_m) > tolerance_m:
        return None
    return sample


def _twist_from_endpoints(
    start: Tuple[float, float], end: Tuple[float, float]
) -> Optional[float]:
    start_distance, start_cross = start
    end_distance, end_cross = end
    measured_distance = abs(end_distance - start_distance)
    if not all(math.isfinite(value) for value in (start_distance, start_cross, end_distance, end_cross)):
        return None
    if measured_distance <= 0.0:
        return None
    return (end_cross - start_cross) / measured_distance


@dataclass
class RawFrame:
    ts_us: int
    cross_level_mm: float
    twist_mm_per_m: float
    chainage_m: float
    gauge_mm: float
    encoder_count: int
    scl_ok: bool
    encoder_ok: bool


class GPSDReader:
    """Non-blocking gpsd client.

    gpsd only provides latitude/longitude after satellite fix. Until TPV mode is
    2 or 3, this reader deliberately returns 0.0 so the CSV does not contain a
    fake location.
    """

    def __init__(self):
        self._sock = None
        self._buf = ""
        self._next_connect = 0.0
        self._lat = 0.0
        self._lon = 0.0
        self._speed = 0.0
        self._mode = 0
        self._last_fix = 0.0

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
        self._sock = None

    def _connect(self) -> None:
        now = time.time()
        if self._sock is not None or now < self._next_connect:
            return
        self._next_connect = now + 5.0
        try:
            sock = socket.create_connection((GPSD_HOST, GPSD_PORT), timeout=0.25)
            sock.setblocking(False)
            sock.sendall(b'?WATCH={"enable":true,"json":true};\n')
            self._sock = sock
        except Exception:
            self.close()

    def poll(self) -> Dict[str, float]:
        self._connect()
        if self._sock is None:
            return self.latest()

        try:
            while True:
                readable, _, _ = select.select([self._sock], [], [], 0)
                if not readable:
                    break
                chunk = self._sock.recv(4096)
                if not chunk:
                    self.close()
                    break
                self._buf += chunk.decode("ascii", "ignore")
                while "\n" in self._buf:
                    line, self._buf = self._buf.split("\n", 1)
                    self._handle_line(line.strip())
        except Exception:
            self.close()
        return self.latest()

    def _handle_line(self, line: str) -> None:
        if not line:
            return
        try:
            msg = json.loads(line)
        except Exception:
            return
        if msg.get("class") != "TPV":
            return
        try:
            self._mode = int(msg.get("mode", self._mode or 0))
        except Exception:
            self._mode = 0
        if self._mode >= 2 and "lat" in msg and "lon" in msg:
            self._lat = float(msg["lat"])
            self._lon = float(msg["lon"])
            self._speed = float(msg.get("speed", 0.0) or 0.0)
            self._last_fix = time.time()

    def latest(self) -> Dict[str, float]:
        fresh = self._last_fix > 0.0 and (time.time() - self._last_fix) <= GPS_STALE_SECONDS
        return {
            "lat": self._lat if fresh else 0.0,
            "lon": self._lon if fresh else 0.0,
            "speed": self._speed if fresh else 0.0,
            "gps_mode": self._mode,
            "gps_ok": bool(fresh),
        }


class SharedMemoryBridge:
    def __init__(self, cfg: Optional[dict] = None):
        self.cfg = cfg or {}
        self._fd = None
        self._shm = None
        self._gps = GPSDReader()
        self._last_update_count = None
        self._encoder_count = 0
        self._gauge_hist: Deque[float] = deque(maxlen=GAUGE_AVG_TAPS)
        self._dist_hist: Deque[float] = deque(maxlen=DIST_AVG_TAPS)
        self._display = {
            "gauge": 0.0,
            "cross": 0.0,
            "twist": 0.0,
            "dist": 0.0,
            "lat": 0.0,
            "lon": 0.0,
            "speed": 0.0,
            "scl_ok": False,
            "encoder_ok": False,
            "encoder_count": 0,
            "raw_cross_mm": 0.0,
            "raw_twist_mm_m": 0.0,
            "raw_gauge_mm": 0.0,
            "ts": 0,
        }
        self._last_motion_sample = None
        self._chainage_offset = None
        self._speed_last_dist = None
        self._speed_last_ts_us = None
        self._speed_kmh = 0.0
        self._session_zero_cross_mm = 0.0
        self._zero_calibrated = True
        self._twist_sample_step_m = 0.25
        self._twist_baseline_m = 3.0
        self._twist_step_samples: Dict[int, Tuple[float, float]] = {}
        self._twist_boundary_samples: Dict[int, Tuple[float, float]] = {}
        self._last_completed_chord: int = 0
        self._twist_endpoints = {
            "twist_start_dist_m": None,
            "twist_start_cross_mm": None,
            "twist_end_dist_m": None,
            "twist_end_cross_mm": None,
            "twist_distance_m": None,
        }

    def close(self) -> None:
        self._gps.close()
        if self._shm is not None:
            try:
                self._shm.close()
            except Exception:
                pass
            self._shm = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except Exception:
                pass
            self._fd = None

    def reset_display_reference(self) -> None:
        self._chainage_offset = self._display.get("raw_dist_m", 0.0)
        self._last_motion_sample = None
        self._speed_last_dist = None
        self._speed_last_ts_us = None
        self._speed_kmh = 0.0
        self._gauge_hist.clear()
        self._dist_hist.clear()
        self._twist_step_samples.clear()
        self._twist_boundary_samples.clear()
        self._last_completed_chord = 0
        self._twist_endpoints = {
            "twist_start_dist_m": None,
            "twist_start_cross_mm": None,
            "twist_end_dist_m": None,
            "twist_end_cross_mm": None,
            "twist_distance_m": None,
        }
        self._display.update({
            "twist": 0.0,
            "dist": 0.0,
            "raw_twist_mm_m": 0.0,
        })
        self._display.update(self._twist_endpoints)

    def _ensure_open(self) -> None:
        if self._shm is not None:
            return
        self._fd = os.open(SHM_PATH, os.O_RDONLY)
        self._shm = mmap.mmap(self._fd, SHM_STRUCT.size, access=mmap.ACCESS_READ)

    def read_next_frame(self, require_new: bool = True, timeout_s: float = 2.0) -> RawFrame:
        self._ensure_open()
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            self._shm.seek(0)
            raw1 = self._shm.read(SHM_STRUCT.size)
            vals1 = SHM_STRUCT.unpack(raw1)
            seq1 = vals1[2]
            if seq1 & 1:
                time.sleep(0.005)
                continue

            self._shm.seek(0)
            raw2 = self._shm.read(SHM_STRUCT.size)
            vals2 = SHM_STRUCT.unpack(raw2)
            if vals2[2] != seq1 or (vals2[2] & 1):
                time.sleep(0.005)
                continue

            magic, version, _seq, update_count, ts_us, cl_mm, tw_mm_m, ch_m, gauge_mm, enc_count, scl_ok, enc_ok, service_ok, _ = vals2
            if magic != SHM_MAGIC or version != SHM_VERSION:
                raise RuntimeError("shared-memory version mismatch")
            if not service_ok:
                raise RuntimeError("sensor service not publishing valid data")
            if require_new and update_count == self._last_update_count:
                time.sleep(1.0 / RAW_POLL_HZ)
                continue

            self._last_update_count = update_count
            self._encoder_count = int(enc_count)
            return RawFrame(
                ts_us=ts_us,
                cross_level_mm=float(cl_mm),
                twist_mm_per_m=float(tw_mm_m),
                chainage_m=float(ch_m),
                gauge_mm=float(gauge_mm),
                encoder_count=int(enc_count),
                scl_ok=bool(scl_ok),
                encoder_ok=bool(enc_ok),
            )
        raise TimeoutError("timed out waiting for sensor frame")

    def _apply_cfg(self, frame: RawFrame) -> Dict[str, float]:
        incl = self.cfg.get("incl", {})
        enc = self.cfg.get("encoder", {})

        # Step 1: Apply straight-track inclinometer calibration (offset + scale factor)
        cross = (frame.cross_level_mm - float(incl.get("offset", 0.0))) * float(incl.get("factor", 1.0))

        # Step 2: Apply curved-track CANT correction when a curve mode is active.
        # The SCL3300 inclinometer under-reads cant on curved track (error grows with cant
        # magnitude). The correction was derived from field tests at 5 reference cant levels
        # (44.9 → 107 mm NB; -45.65 → -107.9 mm SB):
        #   Actual CANT = scale × measured_cross + offset
        # Coefficients are read from cfg["curve_cal"] (fallback to module constants).
        track_mode = str(self.cfg.get("permissible_limits", {}).get("track_mode", "straight")).lower()
        if track_mode.startswith("curve"):
            cc = self.cfg.get("curve_cal", {})
            cc_scale  = float(cc.get("scale",  CURVE_CANT_SCALE))
            cc_offset = float(cc.get("offset", CURVE_CANT_OFFSET))
            cross = cc_scale * cross + cc_offset

        twist = frame.twist_mm_per_m

        # Step 3: Apply Track Gauge linear calibration (corrects slope + offset)
        gc = self.cfg.get("gauge_cal", {})
        gc_scale  = float(gc.get("scale",  GAUGE_CAL_SCALE))
        gc_offset = float(gc.get("offset", GAUGE_CAL_OFFSET))
        gauge = gc_scale * frame.gauge_mm + gc_offset
        # Use sensor_service's direct calibrated chainage_m from shared memory,
        # which accurately accounts for PRU 4X vs GPIO 2X decode.
        if frame.chainage_m != 0.0 or frame.encoder_count == 0:
            raw_dist = abs(frame.chainage_m)
        else:
            raw_dist = abs(encoder_distance_m(frame.encoder_count, float(enc.get("scale", 1.0)), float(enc.get("factor", 1.0))))
        if self._chainage_offset is None:
            self._chainage_offset = raw_dist
        # Show travelled distance from the session start regardless of
        # encoder direction; previously reverse motion was clipped to 0.0.
        dist = abs(raw_dist - self._chainage_offset)
        return {
            "cross": cross,
            "twist": twist,
            "gauge": gauge,
            "dist": dist,
            "raw_dist_m": raw_dist,
        }

    def begin_encoder_calibration(self) -> int:
        return self._encoder_count

    def encoder_calibration_readout(self, start_count: int) -> Dict[str, float]:
        enc = self.cfg.get("encoder", {})
        raw_counts = self._encoder_count - int(start_count)
        return {
            "raw_counts": abs(raw_counts),
            "distance_m": abs(encoder_distance_m(
                raw_counts,
                float(enc.get("scale", 1.0)),
                float(enc.get("factor", 1.0)),
            )),
            "factor": float(enc.get("factor", 1.0)),
            "scale": float(enc.get("scale", 1.0)),
            "calibrated": bool(enc.get("calibrated", False)),
        }

    def finish_encoder_calibration(self, start_count: int, true_m: float) -> Dict[str, float]:
        raw_counts = self._encoder_count - int(start_count)
        factor = compute_encoder_factor(
            raw_counts,
            true_m,
            float(self.cfg["encoder"]["scale"]),
        )
        self.set_encoder_factor(factor)
        return {"raw_counts": abs(raw_counts), "true_m": float(true_m), "factor": factor}

    def set_encoder_factor(self, factor: float, calibrated: bool = True) -> None:
        factor = float(factor)
        if not math.isfinite(factor) or not CAL_FACTOR_MIN <= factor <= CAL_FACTOR_MAX:
            raise ValueError(f"Encoder factor must be between {CAL_FACTOR_MIN} and {CAL_FACTOR_MAX}.")
        self.cfg["encoder"]["factor"] = round(factor, 6)
        self.cfg["encoder"]["calibrated"] = bool(calibrated)

    def calibrate_zero(self, seconds: float = ZERO_CAPTURE_SECONDS) -> float:
        samples: List[float] = []
        start = time.time()
        while time.time() - start < seconds:
            frame = self.read_next_frame(require_new=True, timeout_s=2.0)
            values = self._apply_cfg(frame)
            samples.append(values["cross"])
        if not samples:
            raise RuntimeError("zero calibration did not collect any inclinometer samples")
        self._session_zero_cross_mm = statistics.mean(samples)
        self._zero_calibrated = True
        self._display["cross"] = 0.0
        return self._session_zero_cross_mm

    def _smooth_display(self, values: Dict[str, float], frame: RawFrame) -> Dict[str, float]:
        raw_cross = values["cross"] - self._session_zero_cross_mm
        cross = _rounded(raw_cross)

        self._gauge_hist.append(values["gauge"])
        self._dist_hist.append(values["dist"])

        gauge_avg = _queue_mean(self._gauge_hist)
        dist_avg = _queue_mean(self._dist_hist)
        session_dist = max(0.0, values["dist"])
        display_dist = _rounded(session_dist)
        step_index = int(round(session_dist / self._twist_sample_step_m)) if self._twist_sample_step_m > 0 else 0
        self._twist_step_samples[step_index] = (session_dist, cross)
        oldest_distance = max(0.0, session_dist - 2.0 * self._twist_baseline_m)
        self._twist_step_samples = {
            index: sample for index, sample in self._twist_step_samples.items()
            if sample[0] >= oldest_distance
        }

        completed_chords = int(display_dist / self._twist_baseline_m) if self._twist_baseline_m > 0 else 0
        if completed_chords < 1:
            twist_raw = 0.0
            self._last_completed_chord = 0
        else:
            if completed_chords > self._last_completed_chord:
                self._last_completed_chord = completed_chords
                samples = list(self._twist_step_samples.values())
                target_start = (completed_chords - 1) * self._twist_baseline_m
                target_end = completed_chords * self._twist_baseline_m
                tolerance = self._twist_sample_step_m
                start_boundary = completed_chords - 1
                sample_start = self._twist_boundary_samples.get(start_boundary)
                if sample_start is None:
                    sample_start = _nearest_twist_sample(samples, target_start, tolerance)
                sample_end = self._twist_boundary_samples.get(completed_chords)
                if sample_end is None:
                    sample_end = _nearest_twist_sample(samples, target_end, tolerance)
                calculated_twist = (
                    _twist_from_endpoints(sample_start, sample_end)
                    if sample_start is not None and sample_end is not None
                    else None
                )
                if calculated_twist is not None:
                    twist_raw = calculated_twist
                    self._twist_boundary_samples[start_boundary] = sample_start
                    self._twist_boundary_samples[completed_chords] = sample_end
                    self._twist_boundary_samples = {
                        boundary: sample
                        for boundary, sample in self._twist_boundary_samples.items()
                        if boundary >= start_boundary
                    }
                    self._twist_endpoints = {
                        "twist_start_dist_m": sample_start[0],
                        "twist_start_cross_mm": sample_start[1],
                        "twist_end_dist_m": sample_end[0],
                        "twist_end_cross_mm": sample_end[1],
                        "twist_distance_m": abs(sample_end[0] - sample_start[0]),
                    }
                else:
                    twist_raw = self._display.get("raw_twist_mm_m", 0.0)
            else:
                twist_raw = self._display.get("raw_twist_mm_m", 0.0)

        self._display["cross"] = cross
        self._display["twist"] = _rounded_twist(twist_raw)
        self._display["gauge"] = _rounded(_stable_update(self._display["gauge"], gauge_avg, GAUGE_DEADBAND_MM))
        self._display["dist"] = _rounded_dist(_stable_update(self._display["dist"], dist_avg, DIST_DEADBAND_M))
        gps = self._gps.poll()
        self._display["lat"] = gps["lat"]
        self._display["lon"] = gps["lon"]

        # Compute instantaneous trolley speed (km/h) from encoder distance delta / time delta
        raw_dist_m = values["raw_dist_m"]
        ts_us = frame.ts_us
        if self._speed_last_ts_us is None or ts_us <= self._speed_last_ts_us:
            self._speed_last_dist = raw_dist_m
            self._speed_last_ts_us = ts_us
        else:
            dt_s = (ts_us - self._speed_last_ts_us) / 1_000_000.0
            if dt_s >= 0.15:
                dd_m = abs(raw_dist_m - self._speed_last_dist)
                inst_kmh = (dd_m / dt_s) * 3.6
                if inst_kmh < 0.05:
                    self._speed_kmh = 0.0
                else:
                    self._speed_kmh = 0.5 * inst_kmh + 0.5 * self._speed_kmh
                self._speed_last_dist = raw_dist_m
                self._speed_last_ts_us = ts_us
        self._display["speed"] = round(self._speed_kmh, 1)
        self._display["gps_mode"] = gps["gps_mode"]
        self._display["gps_ok"] = gps["gps_ok"]
        self._display["scl_ok"] = frame.scl_ok
        self._display["encoder_ok"] = frame.encoder_ok
        self._display["encoder_count"] = frame.encoder_count
        self._display["raw_cross_mm"] = raw_cross
        self._display["raw_twist_mm_m"] = twist_raw
        self._display["raw_gauge_mm"] = values["gauge"]
        self._display["raw_dist_m"] = values["raw_dist_m"]
        self._display.update(self._twist_endpoints)
        self._display["ts"] = frame.ts_us
        return dict(self._display)

    def next_display_sample(self) -> Dict[str, float]:
        if not self._zero_calibrated:
            self.calibrate_zero()
        frame = self.read_next_frame(require_new=True)
        values = self._apply_cfg(frame)
        return self._smooth_display(values, frame)

    def is_moving(self, display_sample: Dict[str, float]) -> bool:
        """Return True only when the trolley is physically moving along the track.

        Movement is determined by the wheel rotary encoder pulses and survey distance.
        Stationary MEMS inclinometer noise, ambient bench vibrations, and laser ADC
        jitter are excluded so that a stopped trolley reliably sleeps to save power.
        """
        # 1. Physical wheel rotation from rotary encoder (ground truth)
        enc_count = display_sample.get("encoder_count")
        prev_enc = getattr(self, "_last_encoder_count", None)
        self._last_encoder_count = enc_count
        if enc_count is not None and prev_enc is not None and enc_count != prev_enc:
            return True

        # 2. Accumulated survey distance travel (>= 5 mm)
        dist = float(display_sample.get("dist", 0.0))
        prev_dist = getattr(self, "_last_dist_val", None)
        self._last_dist_val = dist
        if prev_dist is not None and abs(dist - prev_dist) >= 0.005:
            return True

        return False

    def diagnose(self, warmup_s: float = WARMUP_SECONDS, capture_s: float = DIAG_CAPTURE_SECONDS) -> Dict[str, float]:
        raw_cross: List[float] = []
        display_cross: List[float] = []
        display_twist: List[float] = []
        start = time.time()
        while time.time() - start < warmup_s:
            self.next_display_sample()

        capture_start = time.time()
        while time.time() - capture_start < capture_s:
            sample = self.next_display_sample()
            raw_cross.append(sample["raw_cross_mm"])
            display_cross.append(sample["cross"])
            display_twist.append(sample["twist"])

        return {
            "samples": len(raw_cross),
            "raw_cross_min_mm": min(raw_cross) if raw_cross else 0.0,
            "raw_cross_max_mm": max(raw_cross) if raw_cross else 0.0,
            "raw_cross_pkpk_mm": (max(raw_cross) - min(raw_cross)) if raw_cross else 0.0,
            "raw_cross_stdev_mm": statistics.pstdev(raw_cross) if len(raw_cross) > 1 else 0.0,
            "display_cross_min_mm": min(display_cross) if display_cross else 0.0,
            "display_cross_max_mm": max(display_cross) if display_cross else 0.0,
            "display_cross_pkpk_mm": (max(display_cross) - min(display_cross)) if display_cross else 0.0,
            "display_cross_stdev_mm": statistics.pstdev(display_cross) if len(display_cross) > 1 else 0.0,
            "display_twist_min_mm_m": min(display_twist) if display_twist else 0.0,
            "display_twist_max_mm_m": max(display_twist) if display_twist else 0.0,
            "display_twist_pkpk_mm_m": (max(display_twist) - min(display_twist)) if display_twist else 0.0,
        }

    def capture_raw_cross_stats(
        self, sample_count: int = 100, interval_s: float = 0.05
    ) -> Dict[str, float]:
        if sample_count < 2:
            raise ValueError("At least two inclinometer samples are required.")
        if not math.isfinite(interval_s) or interval_s <= 0.0:
            raise ValueError("Sample interval must be greater than zero.")
        samples: List[float] = []
        for _ in range(sample_count):
            frame = self.read_next_frame(require_new=True, timeout_s=2.0)
            if not frame.scl_ok:
                raise RuntimeError(
                    "SCL3300 reported an unhealthy sample during capture; "
                    "check the SPI connection and retry when the sensor is healthy."
                )
            if not math.isfinite(frame.cross_level_mm):
                raise RuntimeError(
                    "SCL3300 produced a non-finite cross-level during capture."
                )
            samples.append(frame.cross_level_mm)
            time.sleep(interval_s)
        if not samples:
            raise RuntimeError("no inclinometer samples captured")
        return {
            "samples": len(samples),
            "mean_mm": statistics.mean(samples),
            "stdev_mm": statistics.pstdev(samples) if len(samples) > 1 else 0.0,
            "min_mm": min(samples),
            "max_mm": max(samples),
            "pkpk_mm": max(samples) - min(samples),
        }


def format_diag(diag: Dict[str, float]) -> str:
    lines = ["Shared-memory diagnostics"]
    for key in [
        "samples",
        "raw_cross_min_mm",
        "raw_cross_max_mm",
        "raw_cross_pkpk_mm",
        "raw_cross_stdev_mm",
        "display_cross_min_mm",
        "display_cross_max_mm",
        "display_cross_pkpk_mm",
        "display_cross_stdev_mm",
        "display_twist_min_mm_m",
        "display_twist_max_mm_m",
        "display_twist_pkpk_mm_m",
    ]:
        value = diag.get(key, 0.0)
        if isinstance(value, float):
            lines.append(f"{key}={value:.4f}")
        else:
            lines.append(f"{key}={value}")
    return "\n".join(lines)
