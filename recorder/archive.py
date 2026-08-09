"""Tolerant reader and integrity check for the raw archive.

A streaming gzip file only gets its end-of-stream marker when it is closed, so
the file for the current hour — or any file whose writer was killed rather than
shut down — decompresses correctly right up to the last flushed byte and then
raises `EOFError`. The records are intact; only the trailer is absent.

That distinction matters because the obvious readers (`zcat`, `pandas`) treat
the missing trailer as a failure and can make a healthy archive look corrupt.
Everything downstream should read through `read_records` instead.

    python3 -m recorder.archive data/raw

This checks the files that exist. It cannot tell you about the ones that do
not: the sink creates a file only when it has something to write, so an outage
covering a whole hour leaves no filename to iterate over. Use `recorder.gaps`
for that.
"""

from __future__ import annotations

import gzip
import json
import sys
import zlib
from collections.abc import Iterator
from pathlib import Path

# A file being appended to can end mid-block, and a writer killed mid-write
# leaves a torn member behind. Python surfaces those as three different
# exceptions depending on where the damage lands.
TRUNCATION_ERRORS = (EOFError, zlib.error, OSError)


class TruncatedArchive(Exception):
    """A file ended mid-stream where no live writer can explain it."""


def read_records(path: Path | str, *, strict: bool = False) -> Iterator[dict]:
    """Yield every complete record, tolerating an unterminated gzip stream.

    A partially written final line is dropped rather than raising: it is the
    one record the writer had not finished flushing, and skipping it is correct.

    That tolerance is only defensible while something is still writing to the
    file. Applied to a closed, superseded file it turns real damage -- bit rot,
    a truncated copy, an interrupted transfer -- into a healthy-looking short
    read, which is the worst available outcome for an archive that is the only
    copy of an unrepeatable feed. Pass `strict=True` for any file that is not
    the newest one for its stream: a truncation then raises `TruncatedArchive`
    instead of quietly ending the iteration.
    """
    with gzip.open(path, "rt") as fh:
        while True:
            try:
                line = fh.readline()
            except TRUNCATION_ERRORS as exc:
                if strict:
                    raise TruncatedArchive(
                        f"{Path(path).name}: {type(exc).__name__}: {exc}"
                    ) from exc
                # Writer still running, or was killed before closing.
                return
            if not line:
                return
            try:
                yield json.loads(line)
            except json.JSONDecodeError as exc:
                if strict:
                    raise TruncatedArchive(f"{Path(path).name}: incomplete final line") from exc
                # Only ever the trailing partial line.
                return


def live_tails(files: list[Path]) -> set[Path]:
    """The one file per stream a writer could still legitimately be appending to.

    Only these may end mid-stream without that meaning damage. "Newest" is
    decided by the hour in the name first and mtime second, because a restart
    within the hour opens a second file for the same hour under a new run id.
    """
    newest: dict[str, Path] = {}
    for path in files:
        stream = path.parent.name
        current = newest.get(stream)
        key = (path.name.split("-")[1:3], path.stat().st_mtime)
        if current is None or key > (current.name.split("-")[1:3], current.stat().st_mtime):
            newest[stream] = path
    return set(newest.values())


def verify(root: Path | str) -> int:
    """Report per-file record counts and time span. Returns files with issues."""
    root = Path(root)
    files = sorted(root.rglob("*.jsonl.gz"))
    if not files:
        print(f"no archive files under {root}")
        return 1

    tails = live_tails(files)
    problems = 0
    total = 0
    for path in files:
        count = 0
        first = last = None
        try:
            # Only the live tail gets the benefit of the doubt.
            for rec in read_records(path, strict=path not in tails):
                count += 1
                stamp = rec.get("rx")
                if first is None:
                    first = stamp
                last = stamp
        except TruncatedArchive as exc:
            print(f"{path.name:32s} TRUNCATED   {exc} (after {count} records)")
            problems += 1
            continue
        except Exception as exc:  # noqa: BLE001 - report, never abort the sweep
            print(f"{path.name:32s} UNREADABLE  {type(exc).__name__}: {exc}")
            problems += 1
            continue
        total += count
        span = f"{first} .. {last}" if first else "(empty)"
        flag = "" if count else "  <-- EMPTY"
        if not count:
            problems += 1
        print(f"{path.name:32s} {count:8d} records  {span}{flag}")

    print(f"\n{len(files)} files, {total} records, {problems} with issues")
    return problems


if __name__ == "__main__":
    sys.exit(1 if verify(sys.argv[1] if len(sys.argv) > 1 else "data/raw") else 0)
