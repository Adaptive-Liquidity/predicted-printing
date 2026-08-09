"""Tests for the capture side: sink, archive, gap detection, streams, backfill.

The bias here is towards the failures that are *silent* — the ones that leave
the process looking healthy and the archive looking complete. A recorder that
crashes tells you it crashed; a recorder that quietly records nothing for
eleven hours does not, and neither does a verifier that only inspects the files
that happen to exist.

    pytest tests/test_recorder.py
"""

from __future__ import annotations

import gzip
import json
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from backfill import polymarket
from recorder import archive, config, gaps
from recorder.main import Recorder
from recorder.sink import JsonlSink
from recorder.streams import (
    SLOW_CONSUMER_CODE,
    ServerClosed,
    StreamRecorder,
    close_code,
)

BASE = datetime(2026, 8, 8, 1, 0, 0, tzinfo=UTC)


def _ns(offset_secs: float) -> int:
    return int((BASE.timestamp() + offset_secs) * 1e9)


def _write_stream_file(directory: Path, stream: str, hour: int, rx_ns_values: list[int]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{stream}-20260808-{hour:02d}Z-test.jsonl.gz"
    with gzip.open(path, "wb") as fh:
        for rx in rx_ns_values:
            line = json.dumps(
                {
                    "rx_ns": rx,
                    "rx": datetime.fromtimestamp(rx / 1e9, UTC).isoformat(),
                    "src": stream,
                    "raw": {"n": rx},
                }
            )
            fh.write(line.encode() + b"\n")
    return path


# --------------------------------------------------------------------------
# gap detection
# --------------------------------------------------------------------------


@pytest.fixture
def holed_archive(tmp_path: Path) -> Path:
    """An rtds archive with both kinds of hole, at exactly known sizes.

    Hours 01Z, 02Z and 04Z are otherwise fully populated at a 10 s cadence, so
    the only two gaps are the ones put there on purpose:

    * a 120 s silence *inside* the 01Z file, which no per-file record count can
      see;
    * no 03Z file at all, which no sweep over existing files can see. Measured
      end to end it is 3610 s: 02Z's last record to 04Z's first.
    """
    root = tmp_path / "raw"
    directory = root / "rtds"
    hour_01 = [_ns(t) for t in range(0, 3600, 10) if not 1000 < t < 1120]
    _write_stream_file(directory, "rtds", 1, hour_01)
    _write_stream_file(directory, "rtds", 2, [_ns(t) for t in range(3600, 7200, 10)])
    _write_stream_file(directory, "rtds", 4, [_ns(t) for t in range(10800, 14400, 10)])
    return root


def test_gap_detector_finds_a_silence_inside_a_file(holed_archive: Path) -> None:
    cov = gaps.scan(holed_archive)["rtds"]
    inner = [g for g in cov.gaps if g.duration_secs < 3600]
    assert len(inner) == 1
    assert inner[0].duration_secs == pytest.approx(120.0, abs=0.01)


def test_gap_detector_finds_an_hour_with_no_file_at_all(holed_archive: Path) -> None:
    cov = gaps.scan(holed_archive)["rtds"]
    assert cov.missing_hours == ["2026-08-08T03Z"]
    # The same hole is also visible as a delta, which is the point: a missing
    # file and a silence are the same event seen two ways.
    spanning = [g for g in cov.gaps if g.duration_secs > 3600]
    assert len(spanning) == 1
    assert spanning[0].duration_secs == pytest.approx(3610.0, abs=0.01)


def test_gap_detector_coverage_is_measured_not_asserted(holed_archive: Path) -> None:
    cov = gaps.scan(holed_archive)["rtds"]
    # 01:00:00 .. 04:59:50 is 14390 s of span, of which 120 + 3610 is missing.
    assert cov.span_secs == pytest.approx(14390.0, abs=0.01)
    assert cov.missing_secs == pytest.approx(3730.0, abs=0.01)
    assert cov.coverage == pytest.approx((14390 - 3730) / 14390, abs=1e-6)


def test_gap_detector_is_quiet_on_a_complete_archive(tmp_path: Path) -> None:
    root = tmp_path / "raw"
    _write_stream_file(root / "rtds", "rtds", 1, [_ns(i) for i in range(600)])
    cov = gaps.scan(root)["rtds"]
    assert cov.gaps == []
    assert cov.missing_hours == []
    assert cov.coverage == 1.0


def test_gap_detector_orders_files_by_content_not_by_name(tmp_path: Path) -> None:
    """Two runs can own the same hour under names that do not sort by time."""
    directory = tmp_path / "raw" / "rtds"
    _write_stream_file(directory, "rtds", 1, [_ns(1800 + i) for i in range(10)]).rename(
        directory / "rtds-20260808-01Z-zzz.jsonl.gz"
    )
    _write_stream_file(directory, "rtds", 1, [_ns(i) for i in range(10)]).rename(
        directory / "rtds-20260808-01Z-aaa9999.jsonl.gz"
    )
    cov = gaps.scan(tmp_path / "raw")["rtds"]
    # Read in name order the later file comes first and the delta goes
    # negative; read in receive order there is exactly one forward gap.
    assert len(cov.gaps) == 1
    assert cov.gaps[0].duration_secs == pytest.approx(1791.0, abs=1.0)


def test_gap_detector_handles_the_pre_run_id_filename(tmp_path: Path) -> None:
    directory = tmp_path / "raw" / "rtds"
    _write_stream_file(directory, "rtds", 1, [_ns(i) for i in range(10)]).rename(
        directory / "rtds-20260808-01Z.jsonl.gz"
    )
    assert gaps.parse_hour("rtds-20260808-01Z.jsonl.gz") == BASE
    assert gaps.scan(tmp_path / "raw")["rtds"].records == 10


# --------------------------------------------------------------------------
# archive: live tail vs real corruption
# --------------------------------------------------------------------------


def _truncate(path: Path, keep_fraction: float = 0.6) -> None:
    blob = path.read_bytes()
    path.write_bytes(blob[: int(len(blob) * keep_fraction)])


def test_truncated_file_reads_tolerantly_by_default(tmp_path: Path) -> None:
    path = _write_stream_file(tmp_path / "rtds", "rtds", 1, [_ns(i) for i in range(500)])
    _truncate(path)
    records = list(archive.read_records(path))
    assert 0 < len(records) < 500


def test_truncated_file_raises_in_strict_mode(tmp_path: Path) -> None:
    path = _write_stream_file(tmp_path / "rtds", "rtds", 1, [_ns(i) for i in range(500)])
    _truncate(path)
    with pytest.raises(archive.TruncatedArchive):
        list(archive.read_records(path, strict=True))


def test_intact_file_is_unaffected_by_strict_mode(tmp_path: Path) -> None:
    path = _write_stream_file(tmp_path / "rtds", "rtds", 1, [_ns(i) for i in range(50)])
    assert len(list(archive.read_records(path, strict=True))) == 50


def test_verify_forgives_the_live_tail_and_reports_older_damage(tmp_path: Path, capsys) -> None:
    directory = tmp_path / "raw" / "rtds"
    old = _write_stream_file(directory, "rtds", 1, [_ns(i) for i in range(500)])
    new = _write_stream_file(directory, "rtds", 2, [_ns(3600 + i) for i in range(500)])
    # Same damage in both: only the newest file has a live writer to explain it.
    _truncate(old)
    _truncate(new)

    problems = archive.verify(tmp_path / "raw")
    out = capsys.readouterr().out
    assert f"{old.name:32s} TRUNCATED" in out
    assert "TRUNCATED" not in out.split(old.name)[-1]
    assert new.name in out
    assert problems == 1


def test_live_tail_is_chosen_by_hour_then_mtime(tmp_path: Path) -> None:
    directory = tmp_path / "raw" / "clob"
    old = _write_stream_file(directory, "clob", 1, [_ns(0)])
    new = _write_stream_file(directory, "clob", 9, [_ns(9 * 3600)])
    assert archive.live_tails([old, new]) == {new}


# --------------------------------------------------------------------------
# sink
# --------------------------------------------------------------------------


def test_run_id_is_unique_even_when_the_pid_repeats(tmp_path: Path) -> None:
    # PID 1 in a container restart loop is the case that matters: reusing a
    # filename would append a fresh member behind a torn one.
    ids = {JsonlSink(tmp_path, "rtds").run_id for _ in range(50)}
    assert len(ids) == 50


def test_sink_round_trips_through_the_tolerant_reader(tmp_path: Path) -> None:
    sink = JsonlSink(tmp_path, "rtds", fsync_secs=0.0)
    for i in range(10):
        sink.write("rtds", {"i": i})
    sink.close()
    path = next((tmp_path / "rtds").glob("*.jsonl.gz"))
    records = list(archive.read_records(path, strict=True))
    assert [r["raw"]["i"] for r in records] == list(range(10))
    assert all(isinstance(r["rx_ns"], int) for r in records)


def test_sink_fsyncs_on_an_interval_not_on_every_write(tmp_path: Path, monkeypatch) -> None:
    """The guarantee is bounded on purpose; per-write fsync is under the CLOB peak."""
    calls = []
    monkeypatch.setattr("recorder.sink.os.fsync", lambda fd: calls.append(fd))
    sink = JsonlSink(tmp_path, "rtds", fsync_secs=3600.0)
    for i in range(100):
        sink.write("rtds", {"i": i})
    assert len(calls) == 1  # the first write only
    sink.close()
    assert len(calls) == 2  # plus the close, which settles the interval


# --------------------------------------------------------------------------
# stream disconnect classification
# --------------------------------------------------------------------------


def _closed(code: int, reason: str = "") -> Exception:
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    return ConnectionClosedError(Close(code, reason), None)


def test_connection_closed_is_not_a_builtin_connection_error() -> None:
    # The whole reason finding #2 existed. If this ever becomes false the
    # classification below can be simplified; until then it cannot.
    assert not isinstance(_closed(1006), ConnectionError)


def test_venue_close_counts_as_a_close_not_a_stall() -> None:
    rec = StreamRecorder(sink=None)
    rec._classify(_closed(1006))
    assert (rec.closes, rec.stalls, rec.errors) == (1, 0, 1)


def test_slow_consumer_close_is_counted_on_its_own() -> None:
    rec = StreamRecorder(sink=None)
    exc = _closed(SLOW_CONSUMER_CODE, "slow consumer: send buffer full")
    assert close_code(exc) == SLOW_CONSUMER_CODE
    rec._classify(exc)
    # Frames were dropped upstream before the close, so this is data loss and
    # has to be visible as data loss.
    assert (rec.closes, rec.slow_consumer) == (1, 1)


def test_watchdog_stall_still_counts_as_a_stall() -> None:
    rec = StreamRecorder(sink=None)
    rec._classify(ConnectionError("rtds silent for 34s (limit 30s)"))
    assert (rec.stalls, rec.closes, rec.clean_closes) == (1, 0, 0)


def test_unexpected_clean_close_is_counted_and_backed_off() -> None:
    rec = StreamRecorder(sink=None)
    first = rec._classify(ServerClosed("rtds closed cleanly by server", 1000))
    second = rec._classify(ServerClosed("rtds closed cleanly by server", 1000))
    assert rec.clean_closes == 2
    # Previously this path raised nothing, logged nothing and reconnected
    # immediately, so a server closing on accept was an unthrottled loop.
    assert second > first >= config.BACKOFF_START


def test_a_productive_session_clears_the_backoff_floor() -> None:
    rec = StreamRecorder(sink=None)
    rec._classify(ServerClosed("closed", 1000))
    rec._classify(ServerClosed("closed", 1000))
    rec.messages = 5  # this session actually delivered something
    rec._classify(_closed(1006))
    assert rec._unproductive_streak == 0


# --------------------------------------------------------------------------
# per-series health
# --------------------------------------------------------------------------


def test_a_series_with_no_window_makes_the_snapshot_unhealthy(tmp_path: Path) -> None:
    settings = config.Settings(data_dir=tmp_path / "raw", status_path=tmp_path / "status.json")
    recorder = Recorder(settings)
    snap = recorder.snapshot()
    # Nothing discovered yet, so every configured series is starved -- the case
    # that used to report healthy because the shared gamma sink was quiet, not
    # stale, and no per-series counter existed to move.
    assert set(snap["series_without_windows"]) == {s.slug for s in config.SERIES}
    assert snap["healthy"] is False
    assert set(snap["series"]) == {s.slug for s in config.SERIES}


def test_recovered_outage_is_appended_to_the_durable_gap_log(tmp_path: Path) -> None:
    settings = config.Settings(
        data_dir=tmp_path / "raw",
        status_path=tmp_path / "status.json",
        gaps_path=tmp_path / "gaps.jsonl",
    )
    recorder = Recorder(settings)
    recorder._record_outage("rtds", 1_000_000.0, 1_041_556.8)
    recorder._record_outage("clob", 2_000_000.0, 2_000_500.0)

    lines = [json.loads(x) for x in (tmp_path / "gaps.jsonl").read_text().splitlines()]
    assert [r["stream"] for r in lines] == ["rtds", "clob"]
    assert lines[0]["outage_secs"] == pytest.approx(41556.8)
    assert lines[0]["gap_start"].endswith("Z")


def test_unparseable_end_date_costs_one_event_not_the_cycle() -> None:
    from recorder.discovery import _parse_event

    series = config.SERIES[0]
    event = {
        "slug": "btc-updown-15m-1786154400",
        "endDate": "not-a-date",
        "markets": [{"clobTokenIds": '["1","2"]', "conditionId": "0xabc"}],
    }
    assert _parse_event(series, event) is None
    event["endDate"] = "2026-08-08T02:00:00Z"
    assert _parse_event(series, event) is not None


# --------------------------------------------------------------------------
# backfill: recovery instead of destruction
# --------------------------------------------------------------------------


def _member(slug: str) -> bytes:
    return gzip.compress(json.dumps({"event_slug": slug}).encode() + b"\n", 6)


def test_read_windows_resyncs_past_a_damaged_member(tmp_path: Path) -> None:
    path = tmp_path / "windows-20260808.jsonl.gz"
    good_before, damaged, good_after = _member("a"), bytearray(_member("b")), _member("c")
    damaged[len(damaged) // 2] ^= 0xFF  # corrupt the deflate stream, keep the magic
    path.write_bytes(good_before + bytes(damaged) + good_after)

    records, clean_end, damaged_bytes = polymarket.read_windows(path)
    slugs = [r["event_slug"] for r in records]
    # "c" is intact and was previously discarded along with the byte range of
    # the record that actually failed.
    assert slugs == ["a", "c"]
    assert damaged_bytes == len(damaged)
    assert clean_end == len(good_before)


def test_damaged_file_is_not_truncated_by_the_skip_list_scan(tmp_path: Path) -> None:
    store = polymarket.WindowStore(tmp_path, "btc-up-or-down-15m")
    path = store.path_for("20260808")
    damaged = bytearray(_member("b"))
    damaged[len(damaged) // 2] ^= 0xFF
    blob = _member("a") + bytes(damaged) + _member("c")
    path.write_bytes(blob)

    assert store.existing("20260808") == {"a", "c"}
    # Truncating to the last clean boundary would have destroyed "c" to tidy up
    # "b", which was already lost.
    assert path.stat().st_size == len(blob)


def test_torn_tail_is_still_trimmed(tmp_path: Path) -> None:
    store = polymarket.WindowStore(tmp_path, "btc-up-or-down-15m")
    path = store.path_for("20260808")
    clean = _member("a")
    path.write_bytes(clean + _member("b")[:12])
    assert store.existing("20260808") == {"a"}
    assert path.stat().st_size == len(clean)


def test_parse_event_survives_a_short_outcomes_list() -> None:
    series = config.SERIES[0]
    event = {
        "slug": "btc-updown-15m-1786154400",
        "endDate": "2026-08-08T02:00:00Z",
        "markets": [
            {
                "clobTokenIds": '["1","2"]',
                "outcomes": '["Up"]',
                "outcomePrices": '["0","1"]',  # winner is index 1, outcomes has one entry
                "conditionId": "0xabc",
            }
        ],
    }
    row = polymarket.parse_event(series, event)
    assert row is not None and row["winning_index"] == 1
    assert row["winning_outcome"] is None


def test_parse_event_survives_a_malformed_end_date() -> None:
    series = config.SERIES[0]
    event = {"slug": "btc-updown-15m-1786154400", "endDate": "🙂", "markets": [{}]}
    assert polymarket.parse_event(series, event) is None


# --------------------------------------------------------------------------
# binance previous-day fallback
# --------------------------------------------------------------------------


def test_price_at_falls_back_when_the_target_day_was_never_downloaded(monkeypatch) -> None:
    from backfill import binance

    target = datetime(2026, 8, 8, 0, 0, 10, tzinfo=UTC)
    previous_day = "2026-08-07"
    # One kline five seconds before the window opens, on the previous UTC day.
    stamp = int((target.timestamp() - 5) * 1000)

    def fake_day_arrays(symbol: str, iso_day: str):
        if iso_day != previous_day:
            raise binance.MissingDay(f"{symbol} {iso_day} not downloaded")
        if binance.np is not None:
            return (
                binance.np.array([stamp], dtype="<i8"),
                binance.np.array([[1.0, 1.0, 1.0, 64_000.0]], dtype="<f8"),
            )
        return [stamp], [(1.0, 1.0, 1.0, 64_000.0)]

    monkeypatch.setattr(binance, "_day_arrays", fake_day_arrays)
    # Before the fix the first candidate raised and the fallback -- which exists
    # for exactly this midnight case -- never ran.
    assert binance.price_at("BTCUSDT", target.timestamp()) == pytest.approx(64_000.0)


def test_price_at_still_raises_when_neither_day_is_present(monkeypatch) -> None:
    from backfill import binance

    def fake_day_arrays(symbol: str, iso_day: str):
        raise binance.MissingDay(f"{symbol} {iso_day} not downloaded")

    monkeypatch.setattr(binance, "_day_arrays", fake_day_arrays)
    with pytest.raises(binance.MissingDay):
        binance.price_at("BTCUSDT", datetime(2026, 8, 8, tzinfo=UTC).timestamp())


def test_gzip_magic_false_positive_does_not_derail_the_resync(tmp_path: Path) -> None:
    """A 0x1f8b inside compressed bytes must fail to decode and be scanned past."""
    path = tmp_path / "windows-20260808.jsonl.gz"
    damaged = bytearray(_member("b"))
    damaged[len(damaged) // 2] ^= 0xFF
    # Splice a bare magic that decodes to nothing between the damage and "c".
    path.write_bytes(_member("a") + bytes(damaged) + zlib.compress(b"junk") + _member("c"))
    records, _, _ = polymarket.read_windows(path)
    assert [r["event_slug"] for r in records] == ["a", "c"]
