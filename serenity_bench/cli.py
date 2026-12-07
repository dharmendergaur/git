"""Command-line interface (argparse).

    python -m serenity_bench storage --all
"""
import argparse
import sys
from pathlib import Path
from typing import List, Optional, Sequence

from serenity_bench import __version__, runner
from serenity_bench.config import ConfigError, FILE_MODES, OPERATIONS, load_config

DEFAULT_CONFIG = Path("configs") / "storage.yaml"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="serenity_bench",
                                     description="Serenity board benchmarking framework.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="{storage}")
    sub.required = True  # the `required=` keyword only exists on Python 3.7+

    s = sub.add_parser("storage", help="run SSD benchmarks with FIO",
                       description="Run the storage benchmark profiles defined in the YAML config.")
    which = s.add_mutually_exclusive_group(required=True)
    which.add_argument("--all", action="store_true", help="run every enabled profile")
    which.add_argument("--profile", action="append", metavar="NAME",
                       help="run this profile, even if disabled in the YAML (repeatable)")
    s.add_argument("--operation", choices=OPERATIONS, help="run only this operation")
    s.add_argument("--config", default=str(DEFAULT_CONFIG), help=f"YAML config (default: {DEFAULT_CONFIG})")
    s.add_argument("--board", help="board name (overrides the YAML)")
    s.add_argument("--repetitions", type=int, help="repetitions per measurement (overrides the YAML)")
    s.add_argument("--test-dir", help="directory on the SSD under test (overrides the YAML)")
    s.add_argument("--output-dir", help="results directory (overrides the YAML)")
    s.add_argument("--keep-going", action="store_true",
                   help="continue after a failed run instead of stopping")
    s.add_argument("--dry-run", action="store_true", help="print the commands without executing them")
    s.add_argument("--file-mode", choices=FILE_MODES,
                   help="write tests: 'reuse' = overwrite one file in place (like the old Bash scripts), "
                        "'fresh' = new file every run (overrides the YAML)")
    s.add_argument("--allow-tmpfs", action="store_true", default=None,
                   help="development only: allow a RAM filesystem as test directory")
    s.add_argument("-v", "--verbose", action="store_true", help="show debug output on the console")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)
    try:
        if args.repetitions is not None and args.repetitions < 1:
            raise ConfigError("--repetitions must be >= 1")
        cfg = load_config(
            args.config,
            board=args.board,
            repetitions=args.repetitions,
            test_dir=args.test_dir,
            output_dir=args.output_dir,
            allow_tmpfs=args.allow_tmpfs,
            file_mode=args.file_mode,
        )
        profiles = runner.select_profiles(cfg, args.profile, args.all)
        operations = runner.select_operations(cfg, args.operation)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return runner.EXIT_USAGE
    return runner.run_storage(
        cfg, profiles, operations,
        dry_run=args.dry_run, keep_going=args.keep_going, verbose=args.verbose,
        argv=["python", "-m", "serenity_bench"] + argv,
    )
