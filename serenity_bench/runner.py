"""Select benchmarks and execute them strictly one after another.

Only storage exists today; a future ``run_network`` would sit next to
``run_storage`` and reuse the same config / logging / results plumbing.
"""
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from serenity_bench import __version__
from serenity_bench.config import Config, ConfigError, OPERATIONS
from serenity_bench.storage import benchmark, fio
from serenity_bench.storage.results import ResultWriter, format_summary, summarise
from serenity_bench.utils import system
from serenity_bench.utils.logging import add_file_handler, close_handlers, get_logger, setup_logging

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_INTERRUPTED = 0, 1, 2, 130


def select_profiles(cfg: Config, requested: Optional[Sequence[str]], run_all: bool) -> List[str]:
    """--all -> every *enabled* profile; --profile X -> X even if disabled in YAML."""
    if run_all:
        names = [n for n, p in cfg.profiles.items() if p.enabled]
        if not names:
            raise ConfigError("no profiles are enabled in the configuration")
        return names
    names = list(requested or [])
    unknown = [n for n in names if n not in cfg.profiles]
    if unknown:
        raise ConfigError(f"unknown profile(s) {unknown}; available: {list(cfg.profiles)}")
    if not names:
        raise ConfigError("select benchmarks with --all or --profile NAME")
    return list(dict.fromkeys(names))


def select_operations(cfg: Config, requested: Optional[str]) -> List[str]:
    if requested:
        return [requested]  # explicit CLI choice wins over `enabled` in the YAML
    ops = [o for o in OPERATIONS if cfg.operations[o].enabled]
    if not ops:
        raise ConfigError("no operations are enabled in the configuration")
    return ops


def _dry_run(cfg: Config, plan: List[benchmark.Case], log) -> int:
    log.info(f"DRY RUN - board {cfg.board}, {len(plan)} cases x {cfg.repetitions} repetitions "
             f"= {len(plan) * cfg.repetitions} runs. Nothing is executed.")
    log.info(f"Test file: {cfg.test_path}")
    if any(c.operation == "write" for c in plan):
        mode = cfg.operations["write"].file_mode
        log.info("Write file mode: " + (
            "reuse (the file is kept between runs and overwritten in place, like the old Bash scripts)"
            if mode == "reuse" else "fresh (the file is deleted before and after every write run)"))
    for case in plan:
        job = benchmark.make_job(cfg, case)
        log.info(f"\n[{case.profile}/{case.operation}] data={case.data_size_mb} MiB "
                 f"block={case.block_size_mb} MiB (x{cfg.repetitions})")
        if case.operation == "read":
            log.info("  prepare (only if the file is missing/wrong size; then reused): "
                     + fio.format_command(fio.dd_command(cfg.test_path, case.data_size_mb)))
        log.info("  fio:     " + fio.format_command(fio.build_command(cfg.fio_binary, job)))
        need = benchmark.estimated_buffer_mb(cfg, case)
        if need >= 1024:
            log.info(f"  note: FIO buffers may need up to {need} MiB (block size x iodepth)")
    return EXIT_OK


def run_storage(
    cfg: Config,
    profiles: Sequence[str],
    operations: Sequence[str],
    *,
    dry_run: bool = False,
    keep_going: bool = False,
    verbose: bool = False,
    argv: Optional[Sequence[str]] = None,
) -> int:
    log = setup_logging(verbose)
    plan = benchmark.build_plan(cfg, profiles, operations)
    if not plan:
        log.error("nothing to run")
        return EXIT_USAGE
    if dry_run:
        return _dry_run(cfg, plan, log)

    total = len(plan) * cfg.repetitions
    if not cfg.test_dir.is_dir():  # checked before locking so the message is clear
        log.error(f"Pre-flight checks failed:\n  - test_dir {cfg.test_dir} does not exist "
                  "or is not a directory")
        return EXIT_FAILED
    try:
        with system.exclusive_lock(cfg.test_dir):
            return _execute(cfg, plan, total, keep_going, argv, log)
    except system.LockError as exc:
        log.error(f"ERROR: {exc}")
        return EXIT_FAILED
    finally:
        close_handlers()


def _execute(cfg: Config, plan: List[benchmark.Case], total: int, keep_going: bool,
             argv: Optional[Sequence[str]], log) -> int:
    log.info(f"Board {cfg.board}: {len(plan)} cases x {cfg.repetitions} repetitions = {total} runs")
    try:
        report = benchmark.preflight(cfg, plan)
    except benchmark.PreflightError as exc:
        log.error(f"Pre-flight checks failed:\n{exc}")
        return EXIT_FAILED
    for w in report.warnings:
        log.warning(f"WARNING: {w}")

    started = datetime.now()
    writer = ResultWriter(cfg.output_dir, cfg.board, started, cfg.formats, cfg.save_raw_fio_json)
    add_file_handler(writer.log_path)
    log.info(f"Results: {writer.dir}")

    metadata: Dict[str, Any] = {
        "framework_version": __version__,
        "board": cfg.board,
        "started": started.isoformat(timespec="seconds"),
        "finished": None,
        "status": "running",
        "command_line": list(argv) if argv is not None else sys.argv,
        "system": system.collect_system_info(),
        "storage": {
            "test_path": str(cfg.test_path),
            "fio_version": report.info.get("fio_version"),
            "mount": report.info.get("mount"),
            "block_device": report.info.get("block_device"),
            "free_space_mb": report.info.get("free_space_mb"),
        },
        "preflight_warnings": report.warnings,
        "parameters": {
            "repetitions": cfg.repetitions, "direct": cfg.direct,
            "zero_buffers": cfg.zero_buffers, "timeout_s": cfg.timeout_s,
            "profiles": sorted({c.profile for c in plan}),
            "operations": sorted({c.operation for c in plan}),
        },
        "config": cfg.effective,
        "config_file": cfg.source,
        "commands": [],
    }
    writer.write_metadata(metadata)

    commands: Dict[tuple, Dict[str, Any]] = {}
    status, exit_code = "completed", EXIT_OK
    index = 0
    try:
        for case in plan:
            for run in range(1, cfg.repetitions + 1):
                index += 1
                label = (f"[{index}/{total}] {case.profile}/{case.operation} "
                         f"data={case.data_size_mb}MiB bs={case.block_size_mb}MiB "
                         f"run {run}/{cfg.repetitions}")
                row, raw, cmds = benchmark.measure(cfg, case, run, report.skipped.get(case))
                writer.add_row(row, raw)
                entry = commands.setdefault(
                    (case.profile, case.operation, case.data_size_mb, case.block_size_mb),
                    {"profile": case.profile, "operation": case.operation,
                     "data_size_MB": case.data_size_mb, "block_size_MB": case.block_size_mb,
                     "commands": cmds, "runs_executed": 0})
                if row["status"] != fio.SKIPPED:
                    entry["runs_executed"] += 1

                if row["status"] == fio.OK:
                    log.info(f"{label}: {row['speed_MBps']:.2f} MiB/s in {row['time_s']:.3f} s")
                elif row["status"] == fio.SKIPPED:
                    log.info(f"{label}: SKIPPED ({row['error']})")
                else:
                    log.error(f"{label}: {row['status'].upper()} - {row['error']}")
                    exit_code = EXIT_FAILED
                    if not keep_going:
                        status = "aborted"
                        log.error("Stopping after the first failure (use --keep-going to continue).")
                        raise _Abort
    except _Abort:
        pass
    except KeyboardInterrupt:
        status, exit_code = "interrupted", EXIT_INTERRUPTED
        log.error("Interrupted; partial results were kept.")
    except Exception:  # unexpected bug: keep what we have, then re-raise
        status = "crashed"
        log.exception("Unexpected error")
        raise
    finally:
        benchmark.cleanup(cfg)
        metadata["status"] = status
        metadata["finished"] = datetime.now().isoformat(timespec="seconds")
        metadata["commands"] = list(commands.values())
        writer.write_metadata(metadata)
        sweeps = [n for n in {c.profile for c in plan} if cfg.profiles[n].kind == "block_sweep"]
        summary = summarise(writer.rows, sweeps)
        summary["board"], summary["status"] = cfg.board, status
        writer.finalize(summary)
        log.info(format_summary(summary))
        _error_summary(writer.rows, log)
        log.info(f"\nResults saved in {writer.dir} (status: {status})")
    return exit_code



class _Abort(Exception):
    pass


def _error_summary(rows: List[Dict[str, Any]], log) -> None:
    bad = [r for r in rows if r["status"] not in (fio.OK, fio.SKIPPED)]
    if not bad:
        return
    log.error(f"\nError summary: {len(bad)} failed run(s)")
    for r in bad:
        log.error(f"  {r['profile']}/{r['operation']} data={r['data_size_MB']} "
                  f"bs={r['block_size_MB']} run={r['run']}: {r['status']} - {r['error']}")
