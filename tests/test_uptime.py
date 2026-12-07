"""Unit tests for Sub-Zero BLE uptime parsing."""

from __future__ import annotations

import itertools
import math

import pytest

from custom_components.subzero_ble.coordinator import SubZeroData, parse_uptime_seconds


def _parse(value: object) -> int | None:
    return parse_uptime_seconds(SubZeroData(fields={"uptime": value}))


def test_missing_uptime_returns_none() -> None:
    """Missing uptime key stays unknown."""
    assert parse_uptime_seconds(SubZeroData()) is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # 0..99 h: "HH:MM:SS"
        ("00:00:00", 0),
        ("01:02:03", 1 * 3600 + 2 * 60 + 3),
        ("99:59:59", 99 * 3600 + 59 * 60 + 59),
        # 100..999 h: "HHH:MM:S" (ones digit of seconds dropped)
        ("100:00:0", 100 * 3600),
        ("100:00:1", 100 * 3600 + 10),
        ("100:00:5", 100 * 3600 + 50),
        ("999:59:5", 999 * 3600 + 59 * 60 + 50),
        # 1,000..9,999 h: "HHHH:MM:" (both digits of seconds dropped)
        ("1000:00:", 1_000 * 3600),
        ("1000:01:", 1_000 * 3600 + 60),
        ("9999:59:", 9_999 * 3600 + 59 * 60),
        # 10,000..99,999 h: "HHHHH:MM" (second colon and seconds dropped)
        ("10000:00", 10_000 * 3600),
        ("10000:59", 10_000 * 3600 + 59 * 60),
        ("99999:59", 99_999 * 3600 + 59 * 60),
        # 100,000..999,999 h: "HHHHHH:M" (ones digit of minutes dropped)
        ("100000:0", 100_000 * 3600),
        ("100000:5", 100_000 * 3600 + 50 * 60),
        ("999999:5", 999_999 * 3600 + 50 * 60),
        # 1,000,000..9,999,999 h: "HHHHHHH:" (both digits of minutes dropped)
        ("1000000:", 1_000_000 * 3600),
        ("9999999:", 9_999_999 * 3600),
    ],
)
def test_eight_char_firmware_formats(raw: str, expected: int) -> None:
    """Parse every 8-char snprintf("%02d:%02d:%02d") truncation regime."""
    assert len(raw) == 8
    assert _parse(raw) == expected


def test_snprintf_truncation_is_monotonic_across_boundaries() -> None:
    """Simulated firmware snprintf(buf, 9, ...) stays non-decreasing across rollovers."""
    samples = [
        (99, 59, 58),
        (99, 59, 59),
        (100, 0, 0),
        (100, 0, 9),
        (100, 0, 10),
        (100, 0, 59),
        (100, 1, 0),
        (999, 59, 59),
        (1_000, 0, 0),
        (1_000, 0, 59),
        (1_000, 1, 0),
        (9_999, 59, 59),
        (10_000, 0, 0),
        (10_000, 1, 0),
        (99_999, 59, 59),
        (100_000, 0, 0),
        (100_000, 9, 59),
        (100_000, 10, 0),
        (100_000, 59, 59),
        (100_001, 0, 0),
        (999_999, 59, 59),
        (1_000_000, 0, 0),
        (1_000_001, 0, 0),
    ]
    parsed = [
        _parse(f"{hours:02d}:{minutes:02d}:{seconds:02d}"[:8])
        for hours, minutes, seconds in samples
    ]
    assert all(value is not None for value in parsed)
    for earlier, later in itertools.pairwise(parsed):
        assert earlier is not None and later is not None
        assert earlier <= later


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0:0:0", 0),
        ("1:2:3", 1 * 3600 + 2 * 60 + 3),
        ("12:34:5", 12 * 3600 + 34 * 60 + 5),
        ("100:0:5", 100 * 3600 + 5),
        ("100:00:05", 100 * 3600 + 5),
        ("1000:00:05", 1_000 * 3600 + 5),
        ("1000:5:9", 1_000 * 3600 + 5 * 60 + 9),
    ],
)
def test_non_truncated_hms_strings(raw: str, expected: int) -> None:
    """Non-truncated H:M:S strings keep single-second precision."""
    assert _parse(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, 0),
        (42, 42),
        (42.9, 42),
    ],
)
def test_numeric_uptime_values(raw: float, expected: int) -> None:
    """Non-negative numeric seconds pass through as integers."""
    assert _parse(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        True,
        False,
        -1,
        -0.5,
        math.nan,
        math.inf,
        -math.inf,
        [],
        {},
        # Empty / non-colon strings
        "",
        "abc",
        "12345",
        "10000000",
        # Empty components or invalid trailing colons
        ":00:00",
        "1000::",
        "::",
        "100000::",
        "100:00:",
        "1000:0:",
        "10000:0:",
        "10000:00:",
        # Invalid 2-part strings
        "12:34",
        "1000:00",
        "10000:",
        "1234:567",
        ":1234567",
        "10000000:",
        "10000:ab",
        "100000:a",
        "abcde:00",
        # Out-of-range minutes or seconds
        "100:99:0",
        "100:60:0",
        "100:00:6",
        "100:00:9",
        "100:00:a",
        "99:60:00",
        "99:00:60",
        "1000:60:",
        "10000:60",
        "100000:6",
        "100000:9",
        # Wrong digit counts or too many segments
        "1:002:03",
        "1:02:003",
        "1:2:3:4",
        # Signs, spaces, underscores, non-ASCII digits
        "-1:00:00",
        "+1:00:00",
        "01:-2:03",
        "01:02:-3",
        " 1:02:03",
        "01:02:03 ",
        "1_00:00:0",
        "\u0661\u0662:\u0663\u0664:\u0665\u0666",
    ],
)
def test_malformed_and_invalid_values_return_none(raw: object) -> None:
    """Malformed, out-of-range, or wrong-type uptime values return None."""
    assert _parse(raw) is None
