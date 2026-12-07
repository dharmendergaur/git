"""Load and validate the YAML configuration.

The YAML is validated strictly (unknown keys are errors) so that a typo such as
``iodpeth`` can never silently change the benchmark methodology.
"""
import copy
import re
from pathlib import Path
from typing import Any, Dict, NamedTuple, Optional, Tuple

import yaml

OPERATIONS = ("read", "write")
FORMATS = ("csv", "json")
MEMORY_CHECK_MODES = ("warn", "skip", "off")
FILE_MODES = ("reuse", "fresh")
_BOARD_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

DEFAULT_TEST_FILE = "serenity_bench.testfile"


class ConfigError(ValueError):
    """Raised for any invalid or inconsistent configuration."""


class SyncOptions(NamedTuple):
    """FIO write-synchronisation options (all 0 = off).

    fdatasync=N : fdatasync() after every N writes (inside the timed loop)
    fsync=N     : fsync() after every N writes (also flushes metadata)
    end_fsync=1 : one fsync() when the job finishes
    """

    fdatasync: int = 0
    fsync: int = 0
    end_fsync: int = 0


class Operation(NamedTuple):
    name: str
    enabled: bool
    sync: SyncOptions  # only meaningful for "write"
    file_mode: str = "reuse"  # write only: "reuse" (keep the file between runs) | "fresh" (new file every run)


class Profile(NamedTuple):
    name: str
    enabled: bool
    kind: str  # fixed_block | equal_size_block | block_sweep
    ioengine: str
    iodepth: int
    gtod_reduce: int
    write_sync: SyncOptions  # operation default merged with per-profile override
    data_sizes_mb: Tuple[int, ...] = ()
    block_size_mb: Optional[int] = None
    data_size_mb: Optional[int] = None
    block_sizes_mb: Tuple[int, ...] = ()


class Config(NamedTuple):
    board: str
    test_dir: Path
    test_file: str
    repetitions: int
    timeout_s: float
    fio_binary: str
    direct: int
    zero_buffers: int
    allow_tmpfs: bool
    memory_check: str
    free_space_margin_mb: int
    profiles: Dict[str, Profile]
    operations: Dict[str, Operation]
    output_dir: Path
    formats: Tuple[str, ...]
    save_raw_fio_json: bool
    source: Optional[str]
    effective: Dict[str, Any]  # the merged raw configuration, saved in metadata

    @property
    def test_path(self) -> Path:
        return self.test_dir / self.test_file


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _mapping(value: Any, where: str) -> Dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: expected a mapping, got {type(value).__name__}")
    return value


def _check_keys(mapping: Dict[str, Any], allowed: Tuple[str, ...], where: str) -> None:
    unknown = sorted(set(mapping) - set(allowed))
    if unknown:
        raise ConfigError(
            f"{where}: unknown key(s) {', '.join(unknown)} "
            f"(allowed: {', '.join(allowed)})"
        )


def _int(value: Any, where: str, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ConfigError(f"{where}: expected an integer >= {minimum}, got {value!r}")
    return value


def _flag(value: Any, where: str) -> int:
    if isinstance(value, bool):
        return int(value)
    if value in (0, 1):
        return int(value)
    raise ConfigError(f"{where}: expected 0 or 1, got {value!r}")


def _int_list(value: Any, where: str) -> Tuple[int, ...]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{where}: expected a non-empty list of integers")
    return tuple(_int(v, f"{where}[{i}]") for i, v in enumerate(value))


def _deep_merge(base: Dict[str, Any], over: Dict[str, Any]) -> Dict[str, Any]:
    result = copy.deepcopy(base)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge(result[key], value)
        else:
            result[key] = copy.deepcopy(value)
    return result


def _parse_sync(raw: Any, where: str, default: SyncOptions) -> SyncOptions:
    """Parse a sync mapping; keys that are absent keep ``default``'s value."""
    raw = _mapping(raw, where)
    _check_keys(raw, ("fdatasync", "fsync", "end_fsync"), where)
    return SyncOptions(
        fdatasync=_int(raw.get("fdatasync", default.fdatasync), f"{where}.fdatasync", 0),
        fsync=_int(raw.get("fsync", default.fsync), f"{where}.fsync", 0),
        end_fsync=_flag(raw.get("end_fsync", default.end_fsync), f"{where}.end_fsync"),
    )


_PROFILE_KEYS = (
    "enabled", "ioengine", "iodepth", "gtod_reduce", "write_sync",
    "data_sizes_mb", "block_size_mb", "block_size_equals_data_size",
    "data_size_mb", "block_sizes_mb",
)


def _parse_profile(name: str, raw: Any, op_write_sync: SyncOptions) -> Profile:
    where = f"storage.profiles.{name}"
    raw = _mapping(raw, where)
    _check_keys(raw, _PROFILE_KEYS, where)

    ioengine = raw.get("ioengine")
    if not isinstance(ioengine, str) or not ioengine:
        raise ConfigError(f"{where}.ioengine: required (e.g. sync, libaio)")
    common = dict(
        name=name,
        enabled=bool(raw.get("enabled", True)),
        ioengine=ioengine,
        iodepth=_int(raw.get("iodepth", 1), f"{where}.iodepth"),
        gtod_reduce=_flag(raw.get("gtod_reduce", 0), f"{where}.gtod_reduce"),
        write_sync=_parse_sync(raw.get("write_sync"), f"{where}.write_sync", op_write_sync),
    )

    equal = bool(raw.get("block_size_equals_data_size", False))
    has_fixed, has_sweep = "block_size_mb" in raw, "block_sizes_mb" in raw

    if equal:
        if has_fixed or has_sweep or "data_sizes_mb" not in raw or "data_size_mb" in raw:
            raise ConfigError(
                f"{where}: block_size_equals_data_size needs data_sizes_mb and "
                "must not set block_size_mb / block_sizes_mb / data_size_mb"
            )
        return Profile(kind="equal_size_block",
                       data_sizes_mb=_int_list(raw["data_sizes_mb"], f"{where}.data_sizes_mb"),
                       **common)
    if has_sweep:
        if "data_size_mb" not in raw or "data_sizes_mb" in raw or has_fixed:
            raise ConfigError(
                f"{where}: a block sweep needs data_size_mb + block_sizes_mb "
                "(and no data_sizes_mb / block_size_mb)"
            )
        data = _int(raw["data_size_mb"], f"{where}.data_size_mb")
        blocks = _int_list(raw["block_sizes_mb"], f"{where}.block_sizes_mb")
        too_big = [b for b in blocks if b > data]
        if too_big:
            raise ConfigError(f"{where}: block size(s) {too_big} exceed data_size_mb={data}")
        return Profile(kind="block_sweep", data_size_mb=data, block_sizes_mb=blocks, **common)
    if has_fixed and "data_sizes_mb" in raw and "data_size_mb" not in raw:
        block = _int(raw["block_size_mb"], f"{where}.block_size_mb")
        data = _int_list(raw["data_sizes_mb"], f"{where}.data_sizes_mb")
        too_small = [d for d in data if d < block]
        if too_small:
            raise ConfigError(f"{where}: data size(s) {too_small} are smaller than block_size_mb={block}")
        return Profile(kind="fixed_block", data_sizes_mb=data, block_size_mb=block, **common)

    raise ConfigError(
        f"{where}: cannot determine the experiment type. Use one of: "
        "data_sizes_mb + block_size_mb | data_sizes_mb + block_size_equals_data_size: true | "
        "data_size_mb + block_sizes_mb"
    )


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------
def parse_config(
    raw: Dict[str, Any],
    *,
    source: Optional[str] = None,
    board: Optional[str] = None,
    repetitions: Optional[int] = None,
    test_dir: Optional[str] = None,
    output_dir: Optional[str] = None,
    allow_tmpfs: Optional[bool] = None,
    file_mode: Optional[str] = None,
) -> Config:
    """Validate a raw config dict. Keyword arguments are CLI overrides."""
    raw = copy.deepcopy(_mapping(raw, "config"))
    _check_keys(raw, ("board", "storage", "board_overrides"), "config")

    board_section = _mapping(raw.get("board"), "board")
    _check_keys(board_section, ("name",), "board")
    name = board or board_section.get("name")
    if not isinstance(name, str) or not _BOARD_RE.match(name):
        raise ConfigError(
            "board.name is required (letters, digits, '.', '_', '-'; "
            "set it in the YAML or with --board)"
        )

    # Per-board overrides: board_overrides.<board name> is deep-merged on top.
    overrides = _mapping(raw.pop("board_overrides", None), "board_overrides")
    if name in overrides:
        raw = _deep_merge(raw, _mapping(overrides[name], f"board_overrides.{name}"))
        _check_keys(raw, ("board", "storage"), "config (after board_overrides)")

    storage = _mapping(raw.get("storage"), "storage")
    raw["board"] = {"name": name}
    raw["storage"] = storage

    # CLI overrides win over everything in the YAML.
    if repetitions is not None:
        storage["repetitions"] = repetitions
    if test_dir is not None:
        storage["test_dir"] = test_dir
    if output_dir is not None:
        storage.setdefault("output", {})["directory"] = output_dir
    if allow_tmpfs is not None:
        storage["allow_tmpfs"] = allow_tmpfs
    if file_mode is not None:
        operations_raw = _mapping(storage.get("operations"), "storage.operations")
        write_raw = _mapping(operations_raw.get("write"), "storage.operations.write")
        write_raw["file_mode"] = file_mode
        operations_raw["write"] = write_raw
        storage["operations"] = operations_raw

    _check_keys(
        storage,
        ("test_dir", "test_file", "repetitions", "timeout_s", "allow_tmpfs",
         "memory_check", "free_space_margin_mb", "fio", "profiles", "operations", "output"),
        "storage",
    )

    test_dir_value = storage.get("test_dir")
    if not isinstance(test_dir_value, str) or not test_dir_value:
        raise ConfigError("storage.test_dir is required (a directory on the SSD under test)")
    test_file = storage.get("test_file", DEFAULT_TEST_FILE)
    if not isinstance(test_file, str) or not test_file or "/" in test_file or test_file in (".", ".."):
        raise ConfigError("storage.test_file must be a plain file name (no directory part)")

    timeout_s = storage.get("timeout_s", 600)
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
        raise ConfigError("storage.timeout_s must be a positive number")

    memory_check = storage.get("memory_check", "warn")
    if memory_check not in MEMORY_CHECK_MODES:
        raise ConfigError(f"storage.memory_check must be one of {MEMORY_CHECK_MODES}")

    fio = _mapping(storage.get("fio"), "storage.fio")
    _check_keys(fio, ("binary", "direct", "zero_buffers"), "storage.fio")

    # operations
    ops_raw = _mapping(storage.get("operations"), "storage.operations")
    _check_keys(ops_raw, OPERATIONS, "storage.operations")
    operations: Dict[str, Operation] = {}
    read_raw = _mapping(ops_raw.get("read"), "storage.operations.read")
    _check_keys(read_raw, ("enabled",), "storage.operations.read")
    operations["read"] = Operation("read", bool(read_raw.get("enabled", True)), SyncOptions())
    write_raw = _mapping(ops_raw.get("write"), "storage.operations.write")
    _check_keys(write_raw, ("enabled", "sync", "file_mode"), "storage.operations.write")
    file_mode = write_raw.get("file_mode", "reuse")
    if file_mode not in FILE_MODES:
        raise ConfigError("storage.operations.write.file_mode must be one of %s" % (FILE_MODES,))
    # Default mirrors the original Bash methodology: --fdatasync=1 for writes.
    write_sync = _parse_sync(
        write_raw.get("sync"), "storage.operations.write.sync",
        SyncOptions(fdatasync=1) if "sync" not in write_raw else SyncOptions(),
    )
    operations["write"] = Operation("write", bool(write_raw.get("enabled", True)), write_sync, file_mode)

    # profiles
    profiles_raw = _mapping(storage.get("profiles"), "storage.profiles")
    if not profiles_raw:
        raise ConfigError("storage.profiles: define at least one profile")
    profiles = {str(n): _parse_profile(str(n), p, write_sync) for n, p in profiles_raw.items()}

    # output
    out = _mapping(storage.get("output"), "storage.output")
    _check_keys(out, ("directory", "formats", "save_raw_fio_json"), "storage.output")
    formats = out.get("formats", ["csv", "json"])
    if not isinstance(formats, list) or not formats or any(f not in FORMATS for f in formats):
        raise ConfigError(f"storage.output.formats must be a non-empty list of {FORMATS}")

    return Config(
        board=name,
        test_dir=Path(test_dir_value),
        test_file=test_file,
        repetitions=_int(storage.get("repetitions", 10), "storage.repetitions"),
        timeout_s=float(timeout_s),
        fio_binary=str(fio.get("binary", "fio")),
        direct=_flag(fio.get("direct", 1), "storage.fio.direct"),
        zero_buffers=_flag(fio.get("zero_buffers", 1), "storage.fio.zero_buffers"),
        allow_tmpfs=bool(storage.get("allow_tmpfs", False)),
        memory_check=memory_check,
        free_space_margin_mb=_int(storage.get("free_space_margin_mb", 512), "storage.free_space_margin_mb", 0),
        profiles=profiles,
        operations=operations,
        output_dir=Path(str(out.get("directory", "results"))),
        formats=tuple(formats),
        save_raw_fio_json=bool(out.get("save_raw_fio_json", True)),
        source=source,
        effective=raw,
    )


def load_config(path: Any, **overrides: Any) -> Config:
    """Read ``path`` (YAML) and return a validated :class:`Config`."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config file {path}: {exc}") from exc
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    return parse_config(raw, source=str(path), **overrides)
