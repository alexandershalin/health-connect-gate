"""Minimal stdlib-only FIT (Flexible and Interoperable Data Transfer) binary decoder.

Vendor-neutral core for workout files from Zepp, Garmin, Coros, Suunto, Wahoo, etc.
Decodes CRC-16, ``file_id`` (0), ``session`` (18), ``lap`` (19), and ``record`` (20) HR samples.
Handles little/big-endian definitions, compressed timestamp headers, and developer data fields.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

FIT_EPOCH_UNIX = 631065600  # 1989-12-31T00:00:00Z
FIT_MAGIC = b".FIT"

# Message numbers (FIT Global Profile)
MESG_FILE_ID = 0
MESG_SESSION = 18
MESG_LAP = 19
MESG_RECORD = 20

# Base type code -> (struct_char, size_bytes, invalid_value)
_BASE_TYPES: dict[int, tuple[str, int, Any]] = {
    0x00: ("B", 1, 0xFF),                  # enum
    0x01: ("b", 1, 0x7F),                  # sint8
    0x02: ("B", 1, 0xFF),                  # uint8
    0x83: ("h", 2, 0x7FFF),                # sint16
    0x84: ("H", 2, 0xFFFF),                # uint16
    0x85: ("i", 4, 0x7FFFFFFF),            # sint32
    0x86: ("I", 4, 0xFFFFFFFF),            # uint32
    0x07: ("s", 1, None),                  # string (null-terminated UTF-8)
    0x88: ("f", 4, None),                  # float32
    0x89: ("d", 8, None),                  # float64
    0x0A: ("B", 1, 0x00),                  # uint8z
    0x8B: ("H", 2, 0x0000),                # uint16z
    0x8C: ("I", 4, 0x00000000),            # uint32z
    0x0D: ("B", 1, 0xFF),                  # byte
    0x8E: ("q", 8, 0x7FFFFFFFFFFFFFFF),    # sint64
    0x8F: ("Q", 8, 0xFFFFFFFFFFFFFFFF),    # uint64
    0x90: ("Q", 8, 0x0000000000000000),    # uint64z
}

_CRC_TABLE = (
    0x0000, 0xCC01, 0xD801, 0x1400, 0xF001, 0x3C00, 0x2800, 0xE401,
    0xA001, 0x6C00, 0x7800, 0xB401, 0x5000, 0x9C01, 0x8801, 0x4400,
)

MANUFACTURER_NAMES: dict[int, str] = {
    1: "garmin",
    23: "suunto",
    32: "wahoo_fitness",
    123: "polar",
    255: "development",
    294: "coros",
    308: "zepp",
    322: "huami",
    418: "amazfit",
}

SPORT_NAMES: dict[int, str] = {
    0: "generic",
    1: "running",
    2: "cycling",
    3: "transition",
    4: "fitness_equipment",
    5: "swimming",
    6: "basketball",
    7: "soccer",
    8: "tennis",
    9: "american_football",
    10: "training",
    11: "walking",
    12: "cross_country_skiing",
    13: "alpine_skiing",
    14: "snowboarding",
    15: "rowing",
    16: "mountaineering",
    17: "hiking",
    18: "multisport",
    19: "paddling",
    20: "flying",
    21: "e_biking",
    22: "motorcycling",
    23: "boating",
    24: "driving",
    25: "golf",
    37: "stand_up_paddleboarding",
    41: "kayaking",
    47: "boxing",
    48: "floor_climbing",
    62: "hiit",
    84: "pickleball",
}

SUB_SPORT_NAMES: dict[int, str] = {
    0: "generic",
    1: "treadmill",
    2: "street",
    3: "trail",
    4: "track",
    5: "spin",
    6: "indoor_cycling",
    7: "road",
    8: "mountain",
    17: "lap_swimming",
    18: "open_water",
    19: "flexibility_training",
    20: "strength_training",
    26: "cardio_training",
    27: "indoor_walking",
    43: "pilates",
    44: "yoga",
    52: "stair_climbing",
    58: "virtual_activity",
    70: "elliptical",
}


class FitParseError(ValueError):
    """Raised when binary data is not a valid FIT workout file."""


def fit_crc16(data: bytes | bytearray | memoryview, seed: int = 0) -> int:
    """Compute the FIT protocol CRC-16 checksum (nibble-table algorithm)."""
    crc = seed & 0xFFFF
    for byte in data:
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[byte & 0xF]
        tmp = _CRC_TABLE[crc & 0xF]
        crc = (crc >> 4) & 0x0FFF
        crc = crc ^ tmp ^ _CRC_TABLE[(byte >> 4) & 0xF]
    return crc & 0xFFFF


def fit_ts_to_ms(fit_ts: int) -> int:
    """Convert a FIT timestamp (seconds since 1989-12-31T00:00:00Z) to Unix milliseconds."""
    return (int(fit_ts) + FIT_EPOCH_UNIX) * 1000


def ms_to_iso_utc(ms: int) -> str:
    """Format Unix milliseconds as ISO-8601 UTC string (seconds precision)."""
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(slots=True)
class _FieldDef:
    num: int
    size: int
    base_type: int


@dataclass(slots=True)
class _MesgDef:
    endian: str
    global_mesg: int
    fields: list[_FieldDef]
    dev_fields: list[int]  # sizes only (skipped)


@dataclass(slots=True)
class FitWorkout:
    """Normalized workout extracted from a FIT file."""
    file_id: dict[str, Any] = field(default_factory=dict)
    session: Optional[dict[str, Any]] = None
    laps: list[dict[str, Any]] = field(default_factory=list)
    hr_samples: list[tuple[int, int]] = field(default_factory=list)
    manufacturer: Optional[str] = None
    product: Optional[str] = None
    sport: Optional[str] = None
    sub_sport: Optional[str] = None
    start_ms: Optional[int] = None
    start_utc: Optional[str] = None
    dur_s: Optional[float] = None
    total_calories: Optional[int] = None
    distance_m: Optional[float] = None
    avg_hr: Optional[float] = None
    max_hr: Optional[int] = None
    min_hr: Optional[int] = None
    hr_points: int = 0
    training_effect: Optional[float] = None
    anaerobic_te: Optional[float] = None
    hr_zone_ms: Optional[list[Optional[int]]] = None
    avg_speed_mps: Optional[float] = None
    max_speed_mps: Optional[float] = None
    total_ascent_m: Optional[int] = None
    total_descent_m: Optional[int] = None
    avg_alt_m: Optional[float] = None
    max_alt_m: Optional[float] = None
    min_alt_m: Optional[float] = None


def _decode_field(raw: bytes, base_type: int, endian: str) -> Any:
    spec = _BASE_TYPES.get(base_type)
    if spec is None:
        return None
    fmt_char, unit_size, invalid = spec
    if fmt_char == "s":
        text = raw.split(b"\x00", 1)[0].decode("utf-8", errors="replace")
        return text if text else None
    if len(raw) == 0 or len(raw) % unit_size != 0:
        return None
    count = len(raw) // unit_size
    values = struct.unpack(f"{endian}{count}{fmt_char}", raw)
    if count == 1:
        val = values[0]
        if invalid is not None and val == invalid:
            return None
        if fmt_char in ("f", "d") and val != val:  # NaN
            return None
        return val
    cleaned = [None if (invalid is not None and v == invalid) else v for v in values]
    if all(v is None for v in cleaned):
        return None
    return cleaned


def _extract_message(raw_fields: dict[int, Any], mesg_num: int) -> dict[str, Any]:
    if mesg_num == MESG_FILE_ID:
        return {
            k: raw_fields[f]
            for k, f in (
                ("type", 0),
                ("manufacturer", 1),
                ("product", 2),
                ("serial_number", 3),
                ("time_created", 4),
            )
            if f in raw_fields
        }
    if mesg_num == MESG_SESSION:
        return {
            k: raw_fields[f]
            for k, f in (
                ("timestamp", 253),
                ("start_time", 2),
                ("sport", 5),
                ("sub_sport", 6),
                ("total_elapsed_time", 7),
                ("total_timer_time", 8),
                ("total_distance", 9),
                ("total_calories", 11),
                ("avg_speed", 14),
                ("max_speed", 15),
                ("avg_heart_rate", 16),
                ("max_heart_rate", 17),
                ("total_ascent", 22),
                ("total_descent", 23),
                ("total_training_effect", 24),
                ("avg_altitude", 49),
                ("max_altitude", 50),
                ("time_in_hr_zone", 65),
                ("min_altitude", 71),
                ("total_anaerobic_training_effect", 137),
            )
            if f in raw_fields
        }
    if mesg_num == MESG_LAP:
        return {
            k: raw_fields[f]
            for k, f in (
                ("timestamp", 253),
                ("start_time", 2),
                ("total_elapsed_time", 7),
                ("total_timer_time", 8),
                ("total_distance", 9),
                ("total_calories", 11),
                ("avg_heart_rate", 15),
                ("max_heart_rate", 16),
                ("sport", 25),
            )
            if f in raw_fields
        }
    if mesg_num == MESG_RECORD:
        return {
            k: raw_fields[f]
            for k, f in (("timestamp", 253), ("heart_rate", 3), ("distance", 5))
            if f in raw_fields
        }
    return {}


def _label(value: Any, table: dict[int, str]) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, int):
        return table.get(value, str(value))
    return str(value)


def _scalar_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    return None


def _scalar_num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    return None


def parse_fit(data: bytes, *, verify_crc: bool = True) -> FitWorkout:
    """Parse raw FIT file bytes into a normalized :class:`FitWorkout`.

    Raises :class:`FitParseError` on empty input, invalid header/magic, CRC mismatch,
    truncation, or when the file contains neither session, lap, nor record messages.
    """
    if not data:
        raise FitParseError("empty FIT file")
    if len(data) < 12:
        raise FitParseError(f"FIT header too short: {len(data)} bytes")

    header_size = data[0]
    if header_size < 12 or len(data) < header_size + 2:
        raise FitParseError(f"invalid FIT header size: {header_size} (file {len(data)} bytes)")

    if data[8:12] != FIT_MAGIC:
        raise FitParseError("missing .FIT signature in header")

    data_size = struct.unpack_from("<I", data, 4)[0]
    data_end = header_size + data_size
    if len(data) < data_end + 2:
        raise FitParseError(
            f"truncated FIT payload: expected {data_end + 2} bytes, got {len(data)}"
        )

    if verify_crc:
        if header_size >= 14:
            header_crc = struct.unpack_from("<H", data, 12)[0]
            if header_crc != 0 and fit_crc16(data[:12]) != header_crc:
                raise FitParseError(
                    f"header CRC mismatch: expected 0x{header_crc:04x}, "
                    f"got 0x{fit_crc16(data[:12]):04x}"
                )
        file_crc = struct.unpack_from("<H", data, data_end)[0]
        actual_crc = fit_crc16(data[:data_end])
        if actual_crc != file_crc:
            raise FitParseError(
                f"file CRC mismatch: expected 0x{file_crc:04x}, got 0x{actual_crc:04x}"
            )

    pos = header_size
    local_defs: dict[int, _MesgDef] = {}
    last_ts: Optional[int] = None
    file_id: dict[str, Any] = {}
    sessions: list[dict[str, Any]] = []
    laps: list[dict[str, Any]] = []
    hr_by_ts: dict[int, int] = {}
    has_any_workout_mesg = False

    while pos < data_end:
        rec_hdr = data[pos]
        pos += 1

        if rec_hdr & 0x80:  # Compressed timestamp header
            local_num = (rec_hdr >> 5) & 0x03
            time_offset = rec_hdr & 0x1F
            defn = local_defs.get(local_num)
            if defn is None:
                raise FitParseError(f"undefined local message {local_num} in compressed record")
            if last_ts is not None:
                base = last_ts & ~0x1F
                if time_offset < (last_ts & 0x1F):
                    base += 0x20
                last_ts = base + time_offset
            msg_ts = last_ts
        else:
            is_definition = bool(rec_hdr & 0x40)
            has_dev_fields = bool(rec_hdr & 0x20)
            local_num = rec_hdr & 0x0F

            if is_definition:
                if pos + 5 > data_end:
                    raise FitParseError("truncated FIT definition header")
                _reserved, architecture, global_mesg, num_fields = struct.unpack_from(
                    "<BBHB", data, pos
                )
                # global_mesg follows architecture byte
                if architecture == 1:
                    endian = ">"
                    global_mesg = struct.unpack_from(">H", data, pos + 2)[0]
                elif architecture == 0:
                    endian = "<"
                else:
                    raise FitParseError(f"invalid FIT architecture byte: {architecture}")
                pos += 5

                if pos + num_fields * 3 > data_end:
                    raise FitParseError("truncated FIT definition fields")
                fields: list[_FieldDef] = []
                for _ in range(num_fields):
                    f_num, f_size, f_type = data[pos], data[pos + 1], data[pos + 2]
                    pos += 3
                    fields.append(_FieldDef(f_num, f_size, f_type))

                dev_fields: list[int] = []
                if has_dev_fields:
                    if pos + 1 > data_end:
                        raise FitParseError("truncated FIT developer field count")
                    num_dev = data[pos]
                    pos += 1
                    if pos + num_dev * 3 > data_end:
                        raise FitParseError("truncated FIT developer field definitions")
                    for _ in range(num_dev):
                        dev_fields.append(data[pos + 1])  # size byte
                        pos += 3

                local_defs[local_num] = _MesgDef(endian, global_mesg, fields, dev_fields)
                continue

            defn = local_defs.get(local_num)
            if defn is None:
                raise FitParseError(f"undefined local message {local_num}")
            msg_ts = None

        # Read data message payload
        need_fields = (
            defn.global_mesg in (MESG_FILE_ID, MESG_SESSION, MESG_LAP, MESG_RECORD)
        )
        raw_fields: dict[int, Any] = {}
        for fdef in defn.fields:
            if pos + fdef.size > data_end:
                raise FitParseError("truncated FIT data message")
            if need_fields:
                val = _decode_field(data[pos : pos + fdef.size], fdef.base_type, defn.endian)
                if val is not None:
                    raw_fields[fdef.num] = val
            pos += fdef.size
        for dev_size in defn.dev_fields:
            if pos + dev_size > data_end:
                raise FitParseError("truncated FIT developer field data")
            pos += dev_size

        if not need_fields:
            continue

        ts = _scalar_int(raw_fields.get(253))
        if ts is not None:
            last_ts = ts
            msg_ts = ts
        elif msg_ts is None:
            msg_ts = last_ts

        msg = _extract_message(raw_fields, defn.global_mesg)
        if defn.global_mesg == MESG_FILE_ID:
            if not file_id:
                file_id = msg
        elif defn.global_mesg == MESG_SESSION:
            has_any_workout_mesg = True
            sessions.append(msg)
        elif defn.global_mesg == MESG_LAP:
            has_any_workout_mesg = True
            laps.append(msg)
        elif defn.global_mesg == MESG_RECORD:
            has_any_workout_mesg = True
            hr = _scalar_int(msg.get("heart_rate"))
            if hr is not None and 0 < hr < 255 and msg_ts is not None:
                hr_by_ts[fit_ts_to_ms(msg_ts)] = hr

    if not has_any_workout_mesg:
        raise FitParseError("no session, lap, or record messages found")

    hr_samples = sorted(hr_by_ts.items())
    hr_values = [hr for _, hr in hr_samples]
    primary_session = sessions[0] if sessions else None

    manufacturer = _label(file_id.get("manufacturer"), MANUFACTURER_NAMES)
    product = str(file_id["product"]) if "product" in file_id and file_id["product"] is not None else None

    sport_raw = primary_session.get("sport") if primary_session else None
    if sport_raw is None and laps:
        sport_raw = laps[0].get("sport")
    sport = _label(sport_raw, SPORT_NAMES)
    sub_sport = _label(primary_session.get("sub_sport"), SUB_SPORT_NAMES) if primary_session else None

    # Start time
    start_ts_fit: Optional[int] = None
    if primary_session:
        start_ts_fit = _scalar_int(primary_session.get("start_time"))
        if start_ts_fit is None:
            start_ts_fit = _scalar_int(primary_session.get("timestamp"))
    if start_ts_fit is None and laps:
        start_ts_fit = _scalar_int(laps[0].get("start_time")) or _scalar_int(laps[0].get("timestamp"))
    if start_ts_fit is None:
        start_ts_fit = _scalar_int(file_id.get("time_created"))

    start_ms: Optional[int] = fit_ts_to_ms(start_ts_fit) if start_ts_fit is not None else (
        hr_samples[0][0] if hr_samples else None
    )
    start_utc = ms_to_iso_utc(start_ms) if start_ms is not None else None

    # Duration (seconds)
    dur_s: Optional[float] = None
    if primary_session:
        elapsed = _scalar_num(primary_session.get("total_elapsed_time"))
        timer = _scalar_num(primary_session.get("total_timer_time"))
        if elapsed is not None:
            dur_s = round(elapsed / 1000.0, 3)
        elif timer is not None:
            dur_s = round(timer / 1000.0, 3)
    if dur_s is None and laps:
        lap_durs = [
            _scalar_num(lap.get("total_elapsed_time")) or _scalar_num(lap.get("total_timer_time"))
            for lap in laps
        ]
        valid_durs = [d for d in lap_durs if d is not None]
        if valid_durs:
            dur_s = round(sum(valid_durs) / 1000.0, 3)
    if dur_s is None and len(hr_samples) >= 2:
        dur_s = round((hr_samples[-1][0] - hr_samples[0][0]) / 1000.0, 3)

    # Calories
    total_calories: Optional[int] = None
    if primary_session:
        total_calories = _scalar_int(primary_session.get("total_calories"))
    if total_calories is None and laps:
        cals = [_scalar_int(lap.get("total_calories")) for lap in laps]
        valid_cals = [c for c in cals if c is not None]
        if valid_cals:
            total_calories = sum(valid_cals)

    # Distance (meters)
    distance_m: Optional[float] = None
    if primary_session:
        dist = _scalar_num(primary_session.get("total_distance"))
        if dist is not None:
            distance_m = round(dist / 100.0, 2)
    if distance_m is None and laps:
        dists = [_scalar_num(lap.get("total_distance")) for lap in laps]
        valid_dists = [d for d in dists if d is not None]
        if valid_dists:
            distance_m = round(sum(valid_dists) / 100.0, 2)

    # Heart rate summary
    avg_hr: Optional[float] = None
    max_hr: Optional[int] = None
    min_hr: Optional[int] = min(hr_values) if hr_values else None
    if primary_session:
        s_avg = _scalar_int(primary_session.get("avg_heart_rate"))
        s_max = _scalar_int(primary_session.get("max_heart_rate"))
        if s_avg is not None and 0 < s_avg < 255:
            avg_hr = float(s_avg)
        if s_max is not None and 0 < s_max < 255:
            max_hr = s_max
    if avg_hr is None and hr_values:
        avg_hr = round(sum(hr_values) / len(hr_values), 2)
    if max_hr is None and hr_values:
        max_hr = max(hr_values)

    # Training effect (stored scaled by 10 in FIT)
    training_effect: Optional[float] = None
    anaerobic_te: Optional[float] = None
    hr_zone_ms: Optional[list[Optional[int]]] = None
    avg_speed_mps: Optional[float] = None
    max_speed_mps: Optional[float] = None
    total_ascent_m: Optional[int] = None
    total_descent_m: Optional[int] = None
    avg_alt_m: Optional[float] = None
    max_alt_m: Optional[float] = None
    min_alt_m: Optional[float] = None
    if primary_session:
        te = _scalar_num(primary_session.get("total_training_effect"))
        if te is not None:
            training_effect = round(te / 10.0, 2)
        ate = _scalar_num(primary_session.get("total_anaerobic_training_effect"))
        if ate is not None:
            anaerobic_te = round(ate / 10.0, 2)
        zones_raw = primary_session.get("time_in_hr_zone")
        if isinstance(zones_raw, (list, tuple)) and zones_raw:
            hr_zone_ms = [_scalar_int(z) for z in zones_raw]
        avg_spd = _scalar_num(primary_session.get("avg_speed"))
        if avg_spd is not None:
            avg_speed_mps = round(avg_spd / 1000.0, 3)
        max_spd = _scalar_num(primary_session.get("max_speed"))
        if max_spd is not None:
            max_speed_mps = round(max_spd / 1000.0, 3)
        total_ascent_m = _scalar_int(primary_session.get("total_ascent"))
        total_descent_m = _scalar_int(primary_session.get("total_descent"))
        avg_alt = _scalar_num(primary_session.get("avg_altitude"))
        if avg_alt is not None:
            avg_alt_m = round(avg_alt / 5.0 - 500.0, 1)
        max_alt = _scalar_num(primary_session.get("max_altitude"))
        if max_alt is not None:
            max_alt_m = round(max_alt / 5.0 - 500.0, 1)
        min_alt = _scalar_num(primary_session.get("min_altitude"))
        if min_alt is not None:
            min_alt_m = round(min_alt / 5.0 - 500.0, 1)

    return FitWorkout(
        file_id=file_id,
        session=primary_session,
        laps=laps,
        hr_samples=hr_samples,
        manufacturer=manufacturer,
        product=product,
        sport=sport,
        sub_sport=sub_sport,
        start_ms=start_ms,
        start_utc=start_utc,
        dur_s=dur_s,
        total_calories=total_calories,
        distance_m=distance_m,
        avg_hr=avg_hr,
        max_hr=max_hr,
        min_hr=min_hr,
        hr_points=len(hr_samples),
        training_effect=training_effect,
        anaerobic_te=anaerobic_te,
        hr_zone_ms=hr_zone_ms,
        avg_speed_mps=avg_speed_mps,
        max_speed_mps=max_speed_mps,
        total_ascent_m=total_ascent_m,
        total_descent_m=total_descent_m,
        avg_alt_m=avg_alt_m,
        max_alt_m=max_alt_m,
        min_alt_m=min_alt_m,
    )
