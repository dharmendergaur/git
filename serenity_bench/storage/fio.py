"""The one place that builds FIO command lines, runs FIO and parses its JSON.

FIO is the benchmarking engine; this module only orchestrates it.
"""
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional

from serenity_bench.config import SyncOptions

MIB = 1024 * 1024

# Result statuses (CSV `status` column)
OK = "ok"
FAILED = "failed"      # FIO / dd exited with an error
INVALID = "invalid"    # FIO ran but its output failed validation
TIMEOUT = "timeout"
SKIPPED = "skipped"    # not executed (e.g. memory pre-check)


class FioJob(NamedTuple):
    operation: str            # "read" | "write"
    data_size_mb: int
    block_size_mb: int
    filename: str
    ioengine: str
    iodepth: int
    direct: int
    zero_buffers: int
    gtod_reduce: int
    sync: SyncOptions         # only added to the command for writes
    numjobs: int = 1
    name: str = "testfile"


class FioResult(NamedTuple):
    status: str
    error: str = ""
    time_s: Optional[float] = None
    speed_mibps: Optional[float] = None
    io_bytes: Optional[int] = None
    iodepth_max_observed: Optional[int] = None
    raw: Optional[Dict[str, Any]] = None


# ------------------------------------------------------------------ commands
def build_command(binary: str, job: FioJob) -> List[str]:
    """Build the FIO argv.

    Flag order follows the original Bash commands. ``--iodepth`` is always
    written explicitly (the original sync commands relied on the default of 1,
    which is equivalent); ``--gtod_reduce`` and the sync options appear only
    when enabled, exactly as in the originals.
    """
    cmd = [
        binary,
        f"--name={job.name}",
        f"--size={job.data_size_mb}m",
        f"--filename={job.filename}",
        f"--rw={job.operation}",
        f"--bs={job.block_size_mb}m",
        f"--numjobs={job.numjobs}",
        f"--ioengine={job.ioengine}",
        f"--iodepth={job.iodepth}",
    ]
    if job.gtod_reduce:
        cmd.append(f"--gtod_reduce={job.gtod_reduce}")
    cmd.append(f"--zero_buffers={job.zero_buffers}")
    cmd.append(f"--direct={job.direct}")
    if job.operation == "write":
        if job.sync.fdatasync:
            cmd.append(f"--fdatasync={job.sync.fdatasync}")
        if job.sync.fsync:
            cmd.append(f"--fsync={job.sync.fsync}")
        if job.sync.end_fsync:
            cmd.append(f"--end_fsync={job.sync.end_fsync}")
    cmd.append("--output-format=json")
    return cmd


def dd_command(path: Path, size_mb: int) -> List[str]:
    """Test-file preparation for read tests (outside the timed FIO run)."""
    bs = "bs=1m" if sys.platform == "darwin" else "bs=1M"  # BSD dd wants lowercase; both mean 1 MiB
    return ["dd", "if=/dev/zero", f"of={path}", bs, f"count={size_mb}", "conv=fsync"]


def format_command(cmd: List[str]) -> str:
    return " ".join(shlex.quote(part) for part in cmd)


# ----------------------------------------------------------------- execution
def prepare_file(path: Path, size_mb: int, timeout: float) -> Optional[str]:
    """Create the read-test file with dd. Returns an error message or None."""
    try:
        proc = subprocess.run(dd_command(path, size_mb), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"dd timed out after {timeout:g}s"
    except OSError as exc:
        return f"dd could not be started: {exc}"
    if proc.returncode != 0:
        return f"dd failed (exit {proc.returncode}): {proc.stderr.strip()[-300:]}"
    return None


def run_fio(cmd: List[str], job: FioJob, timeout: float) -> FioResult:
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              universal_newlines=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return FioResult(TIMEOUT, f"fio timed out after {timeout:g}s")
    except OSError as exc:
        return FioResult(FAILED, f"fio could not be started: {exc}")
    if proc.returncode != 0:
        detail = (proc.stderr.strip() or proc.stdout.strip())[-300:]
        return FioResult(FAILED, f"fio exited with {proc.returncode}: {detail}")
    return parse_fio_output(proc.stdout, job)


# ------------------------------------------------------------------- parsing
def _max_iodepth(job_json: Dict[str, Any]) -> Optional[int]:
    """Upper bound of the highest I/O-depth bucket FIO saw in use.

    FIO reports a distribution (buckets 1, 2, 4, 8, 16, 32, >=64), so this is
    the *bucket* bound, not an exact depth.
    """
    levels = job_json.get("iodepth_level")
    if not isinstance(levels, dict):
        return None
    best = None
    for label, pct in levels.items():
        try:
            depth = int(str(label).lstrip(">="))
            if float(pct) > 0 and (best is None or depth > best):
                best = depth
        except (TypeError, ValueError):
            continue
    return best


def parse_fio_output(stdout: str, job: FioJob) -> FioResult:
    """Parse FIO's JSON and validate that the measurement is usable."""
    start = stdout.find("{")  # FIO may print warnings before the JSON document
    if start < 0:
        return FioResult(INVALID, "no JSON found in fio output")
    try:
        data, _ = json.JSONDecoder().raw_decode(stdout[start:])
    except ValueError as exc:
        return FioResult(INVALID, f"fio output is not valid JSON: {exc}")

    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not jobs:
        return FioResult(INVALID, "fio JSON contains no jobs", raw=data)
    entry = jobs[0]
    if entry.get("error", 0) != 0:
        return FioResult(FAILED, f"fio job reported error {entry.get('error')}", raw=data)

    section = entry.get(job.operation)
    if not isinstance(section, dict):
        return FioResult(INVALID, f"no '{job.operation}' section in fio JSON", raw=data)
    try:
        io_bytes = int(section["io_bytes"])
        bw_bytes = float(section["bw_bytes"])
        runtime_ms = float(section["runtime"])
    except (KeyError, TypeError, ValueError) as exc:
        return FioResult(INVALID, f"missing/invalid field in fio JSON: {exc!r}", raw=data)

    expected = job.data_size_mb * MIB
    if io_bytes != expected:
        return FioResult(
            INVALID, f"incomplete job: io_bytes={io_bytes}, expected {expected}",
            io_bytes=io_bytes, raw=data,
        )
    if runtime_ms <= 0 or bw_bytes <= 0:
        return FioResult(
            INVALID, f"non-positive measurement (runtime={runtime_ms} ms, bw_bytes={bw_bytes})",
            io_bytes=io_bytes, raw=data,
        )
    return FioResult(
        OK,
        time_s=runtime_ms / 1000.0,
        speed_mibps=bw_bytes / MIB,
        io_bytes=io_bytes,
        iodepth_max_observed=_max_iodepth(entry),
        raw=data,
    )
