"""Unit tests for stdlib FIT binary parser (all fixtures synthetic in memory).

Run:  python3 -m unittest tests.test_fit_parser -v
"""
import struct
import sys
import unittest
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from fit_parser import (  # noqa: E402
    FIT_EPOCH_UNIX,
    MESG_FILE_ID,
    MESG_LAP,
    MESG_RECORD,
    MESG_SESSION,
    FitParseError,
    fit_crc16,
    parse_fit,
)


def _def_msg(local_num: int, global_mesg: int, fields: list[tuple[int, int, int]], *,
             endian: str = "<", dev_fields: list[tuple[int, int, int]] | None = None) -> bytes:
    """Build a FIT definition message."""
    hdr = 0x40 | (local_num & 0x0F)
    if dev_fields:
        hdr |= 0x20
    arch = 0 if endian == "<" else 1
    out = bytearray([hdr, 0, arch])
    out.extend(struct.pack(f"{endian}H", global_mesg))
    out.append(len(fields))
    for f_num, f_size, f_type in fields:
        out.extend(bytes([f_num, f_size, f_type]))
    if dev_fields:
        out.append(len(dev_fields))
        for d_num, d_size, d_idx in dev_fields:
            out.extend(bytes([d_num, d_size, d_idx]))
    return bytes(out)


def _wrap_fit(body: bytes, *, header_size: int = 14, corrupt_header_crc: bool = False,
              corrupt_file_crc: bool = False) -> bytes:
    if header_size == 14:
        hdr_prefix = struct.pack("<BBHI4s", 14, 0x20, 2100, len(body), b".FIT")
        hdr_crc = fit_crc16(hdr_prefix)
        if corrupt_header_crc:
            hdr_crc ^= 0xFFFF
        header = hdr_prefix + struct.pack("<H", hdr_crc)
    elif header_size == 12:
        header = struct.pack("<BBHI4s", 12, 0x10, 100, len(body), b".FIT")
    else:
        raise ValueError("header_size must be 12 or 14")
    payload = header + body
    file_crc = fit_crc16(payload)
    if corrupt_file_crc:
        file_crc ^= 0x1234
    return payload + struct.pack("<H", file_crc)


def build_synthetic_fit(
    *,
    start_ts_fit: int = 1_100_000_000,
    sport: int = 1,
    sub_sport: int = 0,
    manufacturer: int = 308,
    product: int = 1234,
    dur_ms: int = 1_800_000,
    calories: int = 320,
    distance_cm: int = 500_000,
    avg_hr: int = 145,
    max_hr: int = 172,
    training_effect_x10: int = 34,
    anaerobic_te_x10: int | None = None,
    hr_zone_ms: list[int] | None = None,
    avg_speed_mmps: int | None = None,
    max_speed_mmps: int | None = None,
    total_ascent_m: int | None = None,
    total_descent_m: int | None = None,
    avg_alt_raw: int | None = None,
    max_alt_raw: int | None = None,
    min_alt_raw: int | None = None,
    hr_values: list[int] | None = None,
    endian: str = "<",
    use_compressed_ts: bool = False,
    include_dev_fields: bool = False,
    include_lap: bool = True,
    include_session: bool = True,
    header_size: int = 14,
    corrupt_header_crc: bool = False,
    corrupt_file_crc: bool = False,
) -> bytes:
    body = bytearray()

    # file_id (mesg 0)
    body.extend(_def_msg(0, MESG_FILE_ID, [
        (0, 1, 0x00),  # type = activity (4)
        (1, 2, 0x84),  # manufacturer
        (2, 2, 0x84),  # product
        (4, 4, 0x86),  # time_created
    ], endian=endian))
    body.extend(bytes([0]))
    body.extend(struct.pack(f"{endian}BHHI", 4, manufacturer, product, start_ts_fit))

    # Unknown message to verify clean skipping
    body.extend(_def_msg(4, 21, [(0, 4, 0x86), (1, 1, 0x02)], endian=endian))
    body.extend(bytes([4]))
    body.extend(struct.pack(f"{endian}IB", start_ts_fit, 9))

    # record (mesg 20)
    if hr_values is not None:
        dev_defs = [(0, 2, 0)] if include_dev_fields else None
        if use_compressed_ts:
            body.extend(_def_msg(2, MESG_RECORD, [(3, 1, 0x02)], endian=endian, dev_fields=dev_defs))
            # Anchor timestamp using a lap/normal record first
            body.extend(_def_msg(3, MESG_RECORD, [(253, 4, 0x86), (3, 1, 0x02)], endian=endian))
            for idx, hr in enumerate(hr_values):
                if idx == 0:
                    body.extend(bytes([3]))
                    body.extend(struct.pack(f"{endian}IB", start_ts_fit, hr))
                else:
                    ts_offset = (start_ts_fit + idx * 5) & 0x1F
                    hdr = 0x80 | (2 << 5) | ts_offset
                    body.append(hdr)
                    body.append(hr)
                    if include_dev_fields:
                        body.extend(b"\x01\x02")
        else:
            body.extend(_def_msg(2, MESG_RECORD, [(253, 4, 0x86), (3, 1, 0x02)], endian=endian, dev_fields=dev_defs))
            for idx, hr in enumerate(hr_values):
                body.extend(bytes([2]))
                body.extend(struct.pack(f"{endian}IB", start_ts_fit + idx * 5, hr))
                if include_dev_fields:
                    body.extend(b"\xAA\xBB")

    # lap (mesg 19)
    if include_lap:
        body.extend(_def_msg(5, MESG_LAP, [
            (253, 4, 0x86),
            (2, 4, 0x86),
            (7, 4, 0x86),
            (9, 4, 0x86),
            (11, 2, 0x84),
            (25, 1, 0x00),
        ], endian=endian))
        body.extend(bytes([5]))
        body.extend(struct.pack(
            f"{endian}IIIIHB",
            start_ts_fit + dur_ms // 1000,
            start_ts_fit,
            dur_ms,
            distance_cm,
            calories,
            sport,
        ))

    # session (mesg 18)
    if include_session:
        sess_fields = [
            (253, 4, 0x86),
            (2, 4, 0x86),
            (5, 1, 0x00),
            (6, 1, 0x00),
            (7, 4, 0x86),
            (9, 4, 0x86),
            (11, 2, 0x84),
            (16, 1, 0x02),
            (17, 1, 0x02),
            (24, 1, 0x02),
        ]
        sess_fmt = f"{endian}IIBBIIHBBB"
        sess_vals: list = [
            start_ts_fit + dur_ms // 1000,
            start_ts_fit,
            sport,
            sub_sport,
            dur_ms,
            distance_cm,
            calories,
            avg_hr,
            max_hr,
            training_effect_x10,
        ]
        if avg_speed_mmps is not None:
            sess_fields.append((14, 2, 0x84))
            sess_fmt += "H"
            sess_vals.append(avg_speed_mmps)
        if max_speed_mmps is not None:
            sess_fields.append((15, 2, 0x84))
            sess_fmt += "H"
            sess_vals.append(max_speed_mmps)
        if total_ascent_m is not None:
            sess_fields.append((22, 2, 0x84))
            sess_fmt += "H"
            sess_vals.append(total_ascent_m)
        if total_descent_m is not None:
            sess_fields.append((23, 2, 0x84))
            sess_fmt += "H"
            sess_vals.append(total_descent_m)
        if avg_alt_raw is not None:
            sess_fields.append((49, 2, 0x84))
            sess_fmt += "H"
            sess_vals.append(avg_alt_raw)
        if max_alt_raw is not None:
            sess_fields.append((50, 2, 0x84))
            sess_fmt += "H"
            sess_vals.append(max_alt_raw)
        if hr_zone_ms is not None:
            sess_fields.append((65, 4 * len(hr_zone_ms), 0x86))
            sess_fmt += f"{len(hr_zone_ms)}I"
            sess_vals.extend(hr_zone_ms)
        if min_alt_raw is not None:
            sess_fields.append((71, 2, 0x84))
            sess_fmt += "H"
            sess_vals.append(min_alt_raw)
        if anaerobic_te_x10 is not None:
            sess_fields.append((137, 1, 0x02))
            sess_fmt += "B"
            sess_vals.append(anaerobic_te_x10)
        body.extend(_def_msg(1, MESG_SESSION, sess_fields, endian=endian))
        body.extend(bytes([1]))
        body.extend(struct.pack(sess_fmt, *sess_vals))

    return _wrap_fit(
        bytes(body),
        header_size=header_size,
        corrupt_header_crc=corrupt_header_crc,
        corrupt_file_crc=corrupt_file_crc,
    )


class TestFitParser(unittest.TestCase):
    def test_valid_little_endian_fit(self):
        data = build_synthetic_fit(hr_values=[120, 140, 160, 155])
        w = parse_fit(data)
        self.assertEqual(w.manufacturer, "zepp")
        self.assertEqual(w.product, "1234")
        self.assertEqual(w.sport, "running")
        self.assertEqual(w.sub_sport, "generic")
        self.assertEqual(w.start_ms, (1_100_000_000 + FIT_EPOCH_UNIX) * 1000)
        self.assertEqual(w.dur_s, 1800.0)
        self.assertEqual(w.total_calories, 320)
        self.assertEqual(w.distance_m, 5000.0)
        self.assertEqual(w.avg_hr, 145.0)
        self.assertEqual(w.max_hr, 172)
        self.assertEqual(w.min_hr, 120)
        self.assertEqual(w.hr_points, 4)
        self.assertEqual(w.training_effect, 3.4)
        self.assertEqual(len(w.laps), 1)

    def test_valid_big_endian_with_dev_fields(self):
        data = build_synthetic_fit(
            manufacturer=1,
            sport=2,
            endian=">",
            include_dev_fields=True,
            hr_values=[130, 135, 140],
            header_size=12,
        )
        w = parse_fit(data)
        self.assertEqual(w.manufacturer, "garmin")
        self.assertEqual(w.sport, "cycling")
        self.assertEqual(w.hr_points, 3)
        self.assertEqual(w.min_hr, 130)

    def test_compressed_timestamp_and_dev_fields(self):
        data = build_synthetic_fit(
            hr_values=[110, 112, 115, 118, 120],
            use_compressed_ts=True,
            include_dev_fields=True,
        )
        w = parse_fit(data)
        self.assertEqual(w.hr_points, 5)
        self.assertEqual(w.hr_samples[1][0] - w.hr_samples[0][0], 5000)
        self.assertEqual(w.hr_samples[-1][1], 120)

    def test_empty_file_rejected(self):
        with self.assertRaises(FitParseError):
            parse_fit(b"")

    def test_short_and_bad_magic_rejected(self):
        with self.assertRaises(FitParseError):
            parse_fit(b"short")
        bad = bytearray(build_synthetic_fit(hr_values=[120]))
        bad[8:12] = b".NO!"
        with self.assertRaises(FitParseError):
            parse_fit(bytes(bad))

    def test_bad_file_crc_rejected(self):
        data = build_synthetic_fit(hr_values=[120, 130], corrupt_file_crc=True)
        with self.assertRaises(FitParseError) as ctx:
            parse_fit(data)
        self.assertIn("file CRC mismatch", str(ctx.exception))

    def test_bad_header_crc_rejected(self):
        data = build_synthetic_fit(hr_values=[120], corrupt_header_crc=True)
        with self.assertRaises(FitParseError) as ctx:
            parse_fit(data)
        self.assertIn("header CRC mismatch", str(ctx.exception))

    def test_truncated_payload_rejected(self):
        data = build_synthetic_fit(hr_values=[120, 130])
        with self.assertRaises(FitParseError):
            parse_fit(data[:-5])

    def test_no_workout_messages_rejected(self):
        data = build_synthetic_fit(
            hr_values=None,
            include_lap=False,
            include_session=False,
        )
        with self.assertRaises(FitParseError) as ctx:
            parse_fit(data)
        self.assertIn("no session, lap, or record", str(ctx.exception))

    def test_record_only_fallback(self):
        data = build_synthetic_fit(
            hr_values=[100, 110, 120],
            include_lap=False,
            include_session=False,
        )
        w = parse_fit(data)
        self.assertEqual(w.hr_points, 3)
        self.assertEqual(w.avg_hr, 110.0)
        self.assertEqual(w.max_hr, 120)
        self.assertEqual(w.min_hr, 100)
        self.assertEqual(w.dur_s, 10.0)

    def test_invalid_hr_values_filtered(self):
        data = build_synthetic_fit(hr_values=[0, 130, 255, 140])
        w = parse_fit(data)
        self.assertEqual(w.hr_points, 2)
        self.assertEqual([hr for _, hr in w.hr_samples], [130, 140])

    def test_extended_session_fields_parsed(self):
        data = build_synthetic_fit(
            hr_values=[120, 140],
            anaerobic_te_x10=12,
            hr_zone_ms=[10000, 20000, 30000, 5000, 0, 0],
            avg_speed_mmps=1628,
            max_speed_mmps=7690,
            total_ascent_m=57,
            total_descent_m=55,
            avg_alt_raw=2532,
            max_alt_raw=2583,
            min_alt_raw=2514,
        )
        w = parse_fit(data)
        self.assertEqual(w.anaerobic_te, 1.2)
        self.assertEqual(w.hr_zone_ms, [10000, 20000, 30000, 5000, 0, 0])
        self.assertEqual(w.avg_speed_mps, 1.628)
        self.assertEqual(w.max_speed_mps, 7.69)
        self.assertEqual(w.total_ascent_m, 57)
        self.assertEqual(w.total_descent_m, 55)
        self.assertEqual(w.avg_alt_m, 6.4)
        self.assertEqual(w.max_alt_m, 16.6)
        self.assertEqual(w.min_alt_m, 2.8)


if __name__ == "__main__":
    unittest.main()
