#!/usr/bin/env python3
"""Minimal stand-in for `fio` used by the tests (mimics fio 3.x JSON output).

Env vars:
  FAKE_FIO_FAIL_SIZE_MB=N    exit with an error when --size=Nm
  FAKE_FIO_SHORT_SIZE_MB=N   report fewer io_bytes than requested for --size=Nm
"""
import json
import os
import sys


def main():
    argv = sys.argv[1:]
    if argv == ["--version"]:
        print("fio-3.36-fake")
        return 0
    opts = dict(a[2:].split("=", 1) for a in argv if a.startswith("--") and "=" in a)
    size_mb = int(opts["size"].rstrip("m"))
    bs_mb = int(opts["bs"].rstrip("m"))
    rw, path = opts["rw"], opts["filename"]
    if os.environ.get("FAKE_FIO_FAIL_SIZE_MB") == str(size_mb):
        print("fio: simulated failure", file=sys.stderr)
        return 1
    if rw == "write":
        with open(path, "wb") as fh:
            fh.truncate(size_mb * 1024 * 1024)
    elif not os.path.exists(path) or os.path.getsize(path) < size_mb * 1024 * 1024:
        print("fio: test file missing or too small", file=sys.stderr)
        return 1
    io_bytes = size_mb * 1024 * 1024
    if os.environ.get("FAKE_FIO_SHORT_SIZE_MB") == str(size_mb):
        io_bytes //= 2
    runtime_ms = 10 + size_mb + 40 // bs_mb   # deterministic fake timing; bigger blocks are faster
    bw_bytes = int(io_bytes * 1000 / runtime_ms)
    empty = {"io_bytes": 0, "bw_bytes": 0, "runtime": 0}
    section = {"io_bytes": io_bytes, "bw_bytes": bw_bytes, "bw": bw_bytes // 1024, "runtime": runtime_ms}
    depth = int(opts.get("iodepth", 1))
    levels = {"1": 0.0, "2": 0.0, "4": 0.0, "8": 0.0, "16": 0.0, "32": 0.0, ">=64": 0.0}
    levels[">=64" if depth >= 64 else str(max(b for b in (1, 2, 4, 8, 16, 32) if b <= depth))] = 100.0
    out = {
        "fio version": "fio-3.36-fake",
        "jobs": [{"jobname": opts["name"], "error": 0, "iodepth_level": levels,
                  "read": section if rw == "read" else empty,
                  "write": section if rw == "write" else empty}],
    }
    print("fio: note printed before the JSON document")  # real fio can do this
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
