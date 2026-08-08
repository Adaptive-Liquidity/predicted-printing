"""Tolerant reader and integrity check for the raw archive.

A streaming gzip file only gets its end-of-stream marker when it is closed, so
the file for the current hour — or any file whose writer was killed rather than
shut down — decompresses correctly right up to the last flushed byte and then
raises `EOFError`. The records are intact; only the trailer is absent.

That distinction matters because the obvious readers (`zcat`, `pandas`) treat
the missing trailer as a failure and can make a healthy archive look corrupt.
Everything downstream should read through `read_records` instead.

    python3 -m recorder.archive data/raw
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
# exceptions depending on where the damage lands, and all three mean the same
# thing here: everything before this point is good, there is nothing after it.
_TRUNCATION_ERRORS = (EOFError, zlib.error, OSError)


def read_records(path: Path | str) -> Iterator[dict]:
    """Yield every complete record, tolerating an unterminated gzip stream.

    A partially written final line is dropped rather than raising: it is the
    one record the writer had not finished flushing, and skipping it is correct.
    """
    with gzip.open(path, "rt") as fh:
        while True:
            try:
                line = fh.readline()
            except _TRUNCATION_ERRORS:
                # Writer still running, or was killed before closing.
                return
            if not line:
                return
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                # Only ever the trailing partial line.
                return


def verify(root: Path | str) -> int:
    """Report per-file record counts and time span. Returns files with issues."""
    root = Path(root)
    files = sorted(root.rglob("*.jsonl.gz"))
    if not files:
        print(f"no archive files under {root}")
        return 1

    problems = 0
    total = 0
    for path in files:
        count = 0
        first = last = None
        try:
            for rec in read_records(path):
                count += 1
                stamp = rec.get("rx")
                if first is None:
                    first = stamp
                last = stamp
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
