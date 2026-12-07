"""The three storage experiments: planning, pre-flight checks, one measurement."""
import contextlib
import os
import shutil
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

from serenity_bench.config import Config, Profile
from serenity_bench.storage import fio
from serenity_bench.utils import system

SYNC_ENGINES = ("sync", "psync", "vsync", "mmap")  # iodepth does not apply
RAM_FILESYSTEMS = ("tmpfs", "ramfs", "devtmpfs")
SUSPECT_FILESYSTEMS = ("overlay", "overlayfs", "nfs", "nfs4", "cifs", "smb3", "fuse", "9p", "squashfs")


class PreflightError(RuntimeError):
    """One or more pre-flight checks failed (message lists all of them)."""


class Case(NamedTuple):
    """One (profile, operation, data size, block size) point; run N times."""

    profile: str
    operation: str
    data_size_mb: int
    block_size_mb: int


class PreflightReport:
    """Outcome of the pre-flight checks (warnings, facts for metadata, cases to skip)."""

    def __init__(self) -> None:
        self.warnings = []  # type: List[str]
        self.info = {}  # type: Dict[str, Any]
        self.skipped = {}  # type: Dict[Case, str]


# ----------------------------------------------------------------- planning
def expand_profile(profile: Profile) -> List[Tuple[int, int]]:
    """Return the (data_size_mb, block_size_mb) points of one experiment."""
    if profile.kind == "fixed_block":            # Experiment A: vary data size
        assert profile.block_size_mb is not None
        return [(d, profile.block_size_mb) for d in profile.data_sizes_mb]
    if profile.kind == "equal_size_block":       # Experiment B: block == data
        return [(d, d) for d in profile.data_sizes_mb]
    if profile.kind == "block_sweep":            # Experiment C: vary block size
        assert profile.data_size_mb is not None
        return [(profile.data_size_mb, b) for b in profile.block_sizes_mb]
    raise ValueError(f"unknown profile kind {profile.kind!r}")


def build_plan(cfg: Config, profile_names: Sequence[str], operations: Sequence[str]) -> List[Case]:
    """Ordered list of cases: profiles in the given order, each op, each point."""
    plan: List[Case] = []
    for name in profile_names:
        points = expand_profile(cfg.profiles[name])
        for op in operations:
            plan.extend(Case(name, op, d, b) for d, b in points)
    return plan


def make_job(cfg: Config, case: Case) -> fio.FioJob:
    profile = cfg.profiles[case.profile]
    return fio.FioJob(
        operation=case.operation,
        data_size_mb=case.data_size_mb,
        block_size_mb=case.block_size_mb,
        filename=str(cfg.test_path),
        ioengine=profile.ioengine,
        iodepth=profile.iodepth,
        direct=cfg.direct,
        zero_buffers=cfg.zero_buffers,
        gtod_reduce=profile.gtod_reduce,
        sync=profile.write_sync if case.operation == "write" else fio.SyncOptions(),
    )


def estimated_buffer_mb(cfg: Config, case: Case) -> int:
    """Upper-bound estimate of FIO's I/O buffers: block size x queue depth."""
    profile = cfg.profiles[case.profile]
    depth = 1 if profile.ioengine in SYNC_ENGINES else profile.iodepth
    return case.block_size_mb * depth


# --------------------------------------------------------------- pre-flight
def preflight(cfg: Config, plan: Sequence[Case]) -> PreflightReport:
    """Validate the environment. Raises PreflightError listing every problem."""
    errors: List[str] = []
    report = PreflightReport()
    warn = report.warnings.append

    # FIO / dd
    try:
        report.info["fio_version"] = system.fio_version(cfg.fio_binary)
    except RuntimeError as exc:
        errors.append(str(exc))
    if any(c.operation == "read" for c in plan) and shutil.which("dd") is None:
        errors.append("dd not found (needed to prepare read-test files)")

    # test directory
    directory = cfg.test_dir
    if not directory.is_dir():
        errors.append(f"test_dir {directory} does not exist or is not a directory")
    elif not os.access(directory, os.W_OK | os.X_OK):
        errors.append(f"test_dir {directory} is not writable")
    else:
        _check_filesystem(cfg, report, errors)
        if cfg.test_path.exists():
            errors.append(
                f"{cfg.test_path} already exists; refusing to overwrite it. "
                "Delete it (leftover from an interrupted run?) or set storage.test_file."
            )
        need = max((c.data_size_mb for c in plan), default=0) + cfg.free_space_margin_mb
        free = system.free_space_mb(directory)
        report.info["free_space_mb"] = round(free)
        if free < need:
            errors.append(
                f"not enough free space in {directory}: {free:.0f} MiB free, "
                f"{need} MiB required (largest test file + {cfg.free_space_margin_mb} MiB margin)"
            )
        if cfg.direct:
            ok, msg = system.supports_direct_io(directory)
            if not ok:
                (warn if cfg.allow_tmpfs else errors.append)(
                    f"direct=1 cannot be used in {directory}: {msg}")

    # output directory
    try:
        target = cfg.output_dir / cfg.board
        target.mkdir(parents=True, exist_ok=True)
        if not os.access(target, os.W_OK):
            errors.append(f"output directory {target} is not writable")
    except OSError as exc:
        errors.append(f"cannot create output directory {cfg.output_dir / cfg.board}: {exc}")

    # memory needed by FIO buffers
    avail = system.available_memory_mb()
    report.info["memory_available_mb"] = round(avail) if avail is not None else None
    if cfg.memory_check != "off" and avail is not None:
        for case in plan:
            need_mb = estimated_buffer_mb(cfg, case)
            if need_mb > 0.8 * avail:
                msg = (f"{case.profile}/{case.operation} bs={case.block_size_mb} MiB: FIO buffers "
                       f"may need up to {need_mb} MiB (block size x iodepth) but only "
                       f"{avail:.0f} MiB RAM is available")
                if cfg.memory_check == "skip":
                    report.skipped[case] = msg
                else:
                    warn(msg + " - risk of FIO failure or OOM")
    if report.skipped:
        warn(f"{len(report.skipped)} case(s) will be SKIPPED by the memory pre-check "
             "(storage.memory_check: skip)")

    if errors:
        raise PreflightError("\n".join(f"  - {e}" for e in errors))
    return report


def _check_filesystem(cfg: Config, report: PreflightReport, errors: List[str]) -> None:
    mount = system.mount_info(cfg.test_dir)
    report.info["mount"] = mount
    fstype = mount.get("fstype")
    if fstype is None:
        report.warnings.append(
            f"could not determine the filesystem of {cfg.test_dir} ({mount.get('error')}); "
            "verify manually that it is on the SSD")
        return
    if fstype in RAM_FILESYSTEMS:
        msg = (f"{cfg.test_dir} is on a RAM filesystem ({fstype}); this would benchmark "
               "memory, not the SSD")
        if cfg.allow_tmpfs:
            report.warnings.append(msg + " (allowed by allow_tmpfs)")
        else:
            errors.append(msg)
    elif fstype in SUSPECT_FILESYSTEMS:
        report.warnings.append(
            f"{cfg.test_dir} is on '{fstype}', which may not be the SSD's native filesystem")
    block = system.block_device_info(mount.get("source"))
    report.info["block_device"] = block
    if "error" not in block and system.is_rotational(block):
        report.warnings.append(
            f"device behind {cfg.test_dir} reports ROTA=1 (rotational); "
            "in virtual machines this flag is often unreliable")


# -------------------------------------------------------------- measurement
def _remove(path) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)


def ensure_read_file(cfg: Config, case: Case) -> Tuple[Optional[str], Optional[str]]:
    """Make sure the read-test file exists with exactly the right size.

    The file is created with dd only when missing or of the wrong size, and is
    then reused for every repetition (and every block size) with the same data
    size. Returns (error message or None, dd command if dd was run).
    """
    path = cfg.test_path
    expected = case.data_size_mb * fio.MIB
    try:
        if path.is_file() and path.stat().st_size == expected:
            return None, None
    except OSError:
        pass
    _remove(path)
    dd = fio.format_command(fio.dd_command(path, case.data_size_mb))
    error = fio.prepare_file(path, case.data_size_mb, cfg.timeout_s)
    if error is not None:
        _remove(path)  # never leave a partial file that could be mistaken for a good one
    return error, dd


def cleanup(cfg: Config) -> None:
    """Remove the scratch file (called by the runner when the run ends)."""
    _remove(cfg.test_path)


def measure(cfg: Config, case: Case, run: int,
            skip_reason: Optional[str] = None) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]], List[str]]:
    """Execute one repetition. Returns (CSV row, raw FIO JSON, commands executed).

    Read:  the file is ensured (created once, outside the timed FIO run) and reused.
    Write: file_mode "reuse" (default, as in the old Bash scripts) keeps the file, so
           later runs overwrite it in place; "fresh" deletes it before and after every run.
           In both modes the runner removes the file when the run ends.
    """
    job = make_job(cfg, case)
    cmd = fio.build_command(cfg.fio_binary, job)
    commands: List[str] = []
    path = cfg.test_path

    if skip_reason is not None:
        result = fio.FioResult(fio.SKIPPED, skip_reason)
    elif case.operation == "read":
        error, dd = ensure_read_file(cfg, case)
        if dd:
            commands.append(dd)
        result = fio.FioResult(fio.FAILED, error) if error else fio.run_fio(cmd, job, cfg.timeout_s)
    else:
        fresh = cfg.operations["write"].file_mode == "fresh"
        try:
            if fresh:
                _remove(path)  # every write starts from "no file"
            result = fio.run_fio(cmd, job, cfg.timeout_s)
        finally:
            if fresh:
                _remove(path)
    commands.append(fio.format_command(cmd))

    row = {
        "board": cfg.board,
        "profile": case.profile,
        "operation": case.operation,
        "data_size_MB": case.data_size_mb,
        "block_size_MB": case.block_size_mb,
        "run": run,
        "time_s": "" if result.time_s is None else round(result.time_s, 3),
        "speed_MBps": "" if result.speed_mibps is None else round(result.speed_mibps, 2),
        "status": result.status,
        "ioengine": job.ioengine,
        "iodepth": job.iodepth,
        "iodepth_max_observed": "" if result.iodepth_max_observed is None else result.iodepth_max_observed,
        "direct": job.direct,
        "zero_buffers": job.zero_buffers,
        "gtod_reduce": job.gtod_reduce,
        "fdatasync": job.sync.fdatasync,
        "fsync": job.sync.fsync,
        "end_fsync": job.sync.end_fsync,
        "io_bytes": "" if result.io_bytes is None else result.io_bytes,
        "error": result.error,
        "fio_command": fio.format_command(cmd),
    }
    return row, result.raw, commands
