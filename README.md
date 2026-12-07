# serenity-benchmarks

Storage benchmarking framework for Serenity boards. Python orchestrates, **FIO** measures:
one command runs the configured experiments, repeats each measurement, and saves
standardised CSV/JSON results plus full metadata. Storage only for now; the layout leaves
room for a `network/` package later.

## Requirements

- Linux, Python >= 3.6 (tested on 3.12; written to avoid 3.7+ features)
- `fio` (3.x, JSON output) and `dd` (coreutils) in `PATH`
- `findmnt` / `lsblk` (util-linux) are used for filesystem/device checks and metadata
- `libaio` support in your `fio` build (needed by the `block_sweep` profile)

## Installation

```bash
git clone <repo-url> serenity-benchmarks && cd serenity-benchmarks
python3 -m venv .venv && . .venv/bin/activate
pip install -e .            # installs PyYAML and the `serenity-bench` command
```

(Without installing: `pip install PyYAML`, then run `python -m serenity_bench ...` from the repo root.)

## Benchmarking a new board

1. Clone and install (above).
2. Edit `configs/storage.yaml`: set `board.name` and `storage.test_dir`
   (a directory **on the SSD** under test, not `/tmp`), or pass `--board` / `--test-dir`.
3. Inspect what will run, without executing anything:
   ```bash
   python -m serenity_bench storage --all --dry-run
   ```
4. Run it:
   ```bash
   python -m serenity_bench storage --all
   ```
5. Results are in `results/<board>/<timestamp>/`.

## Experiments (profiles)

| Profile | Experiment | Data sizes (MiB) | Block size (MiB) | Engine / depth | Enabled |
|---|---|---|---|---|---|
| `small` | A: data-size scaling | 10, 20 … 100 | 1 | sync / 1 | yes |
| `large` | A: data-size scaling | 50, 150 … 1050 | 1 | sync / 1 | yes |
| `equal_size_block` | B: block = data size | 10, 60 … 460 (`seq 10 50 500`) | = data size | sync / 1 | **no** (run explicitly) |
| `block_sweep` | C: block-size scaling | 512 | 1, 2, 4 … 512 | libaio / 32 | yes |

Every profile runs for `read` and `write`. `--all` runs the *enabled* profiles;
`--profile equal_size_block` runs a disabled one on request.

For **read** tests the file is *ensured*, not recreated: `dd if=/dev/zero ... bs=1M conv=fsync` creates it
(outside the timed FIO run) only if it is missing or has the wrong size, and it is then reused for all
repetitions and block sizes with that data size. For **write** tests, `operations.write.file_mode` (or `--file-mode` on the command line) decides:
`reuse` (default, like the old Bash scripts) keeps the file so later runs overwrite it in place; `fresh` deletes it
before and after every run. The scratch file is always removed when the run ends.

## Command line

```bash
python -m serenity_bench storage --all                       # all enabled profiles
python -m serenity_bench storage --profile small             # one profile (repeatable)
python -m serenity_bench storage --profile block_sweep --profile large
python -m serenity_bench storage --all --operation read      # read | write
python -m serenity_bench storage --all --repetitions 5
python -m serenity_bench storage --all --board serenity-s1-0094
python -m serenity_bench storage --all --test-dir /mnt/ssd/bench --output-dir /tmp/res
python -m serenity_bench storage --all --file-mode fresh    # write tests: new file every run (default: reuse)
python -m serenity_bench storage --all --keep-going          # don't stop at the first failed run
python -m serenity_bench storage --all --dry-run             # print commands only
python -m serenity_bench storage --all --config configs/other.yaml -v
```

CLI options override the YAML. Exit codes: `0` ok, `1` a run failed / pre-flight failed,
`2` bad usage or config, `130` interrupted.

## Configuration

See the commented `configs/storage.yaml`. Highlights:

- **Strict validation.** Unknown keys are errors, so a typo cannot silently change a parameter.
- **Profile shapes** (exactly one): `data_sizes_mb + block_size_mb` (A),
  `data_sizes_mb + block_size_equals_data_size: true` (B), `data_size_mb + block_sizes_mb` (C).
- **Write synchronisation** is explicit and per profile (`operations.write.sync`, override with
  `profiles.<name>.write_sync`):
  | key | FIO option | meaning |
  |---|---|---|
  | `fdatasync: N` | `--fdatasync=N` | `fdatasync()` after every N writes, inside the timed loop |
  | `fsync: N` | `--fsync=N` | `fsync()` after every N writes (also flushes metadata) |
  | `end_fsync: 1` | `--end_fsync=1` | one `fsync()` when the job finishes |

  Defaults reproduce the original scripts: `fdatasync=1` for experiments A/B, none for experiment C.
- **Different boards:** point `--config` at another file, or add a `board_overrides:` section that is
  deep-merged when the board name matches.
- `storage.test_file` is the scratch file name inside `test_dir`. The run **refuses to start if it already
  exists**, so it can never overwrite existing data. (After a `kill -9`, delete the leftover file.)

## Safety checks before anything runs

FIO and `dd` installed · `test_dir` exists and is writable · filesystem identified with `findmnt`
(**tmpfs/ramfs rejected**, overlay/NFS/FUSE warned, rotational device warned) · block device recorded with
`lsblk` · enough free space (largest file + `free_space_margin_mb`) · `O_DIRECT` actually works in `test_dir` ·
output directory writable · scratch file absent · estimated FIO buffer memory vs `MemAvailable`
(`memory_check: warn|skip|off`) · an exclusive lock so two benchmarks never share an SSD directory.

## Output

```text
results/<board>/<YYYY-MM-DD_HHMMSS>/
├── metadata.json          board, time, OS/kernel/CPU, mount + lsblk device info, FIO version,
│                          effective config, command line, every distinct command executed, status
├── small_read.csv         one CSV per profile x operation, written row by row (crash-safe)
├── small_write.csv  ...
├── results.json           all individual rows (when "json" in output.formats)
├── summary.json           mean / median / sample stdev / min / max per point, best block size, counts
├── raw/                   FIO's own JSON for every run (output.save_raw_fio_json)
└── benchmark.log
```

CSV columns: `board, profile, operation, data_size_MB, block_size_MB, run, time_s, speed_MBps, status`, followed by
the exact setup of that run: `ioengine, iodepth, iodepth_max_observed, direct, zero_buffers, gtod_reduce,
fdatasync, fsync, end_fsync, io_bytes, error, fio_command`.

`status` is `ok`, `failed` (FIO/dd error), `invalid` (FIO ran but output failed validation, e.g.
`io_bytes` != requested size), `timeout`, or `skipped`. Failed runs keep their row (with the error text),
and earlier results are never lost. By default the run stops after the first failure; `--keep-going`
records it and continues. A final error summary is printed.

**Units:** despite the `speed_MBps` column name (kept for compatibility), values are **MiB/s**
(`bw_bytes / 1048576`), and `time_s` is seconds (`runtime` ms / 1000). Sizes are MiB throughout.

## Methodology notes (read before comparing with the old Bash results)

Preserved from the Bash scripts: all sizes/block sizes/repetitions, `--ioengine`, `--iodepth`, `--direct=1`,
`--zero_buffers=1`, `--gtod_reduce=1` (A/B only), `--fdatasync=1` (A/B writes only), `dd ... conv=fsync` for reads.
Intentional, visible differences:

- FIO is asked for `--output-format=json` and the result is read from `bw_bytes`, `runtime`, `io_bytes`;
  no more `grep`/field numbers. The Bash scripts' `run=`/`bw=` and `minimal` field 39/40 values are the
  same quantities, but expect last-digit rounding differences.
- `--iodepth=1` is now written explicitly for the sync profiles (it was the default before; no effect).
- Read-test files are created once per data size and reused (not re-created per repetition). Writes follow `file_mode` (default `reuse`, as in the Bash scripts, which never deleted the file).
- `iodepth_max_observed` is the upper bound of the highest bucket in FIO's I/O-depth distribution
  (buckets 1, 2, 4, 8, 16, 32, >=64), not an exact depth.

Things to keep in mind when interpreting results:

- `direct=1` bypasses the page cache but **not** the filesystem, kernel I/O path, or the SSD's own cache/controller
  (SLC cache, garbage collection, thermal throttling). Repetitions are kept individually so variance is visible.
- `zero_buffers=1` writes all-zero data. Controllers with compression/dedup, and some virtual or
  network-backed devices, can look faster with zeros than with typical data. Configurable via `storage.fio.zero_buffers`.
- FIO reports `runtime` in whole milliseconds. For the smallest datasets (a few ms) this is a visible
  quantisation of both time and throughput.
- `block_sweep` memory: FIO allocates roughly `block size x iodepth` of buffers. At 512 MiB x 32 that
  is potentially 16 GiB. The pre-flight estimate is an upper bound (FIO may use less when only one I/O fits in
  the file); with `memory_check: warn` (default) you get a warning, with `skip` the affected cases are recorded as
  `skipped`.

## Comparing with the old Bash results

`tools/compare_with_old.py` (needs pandas; matplotlib for `--plot`) matches an old CSV
(`data_size_MB,block_size_MB,Run,Time_s,speed_MBps`) against a results directory and flags points whose
means differ by more than `--tol` percent (default 15) and more than the run-to-run spread:

```bash
python tools/compare_with_old.py --old old/small_write.csv \
    --new results/<board>/<timestamp> --profile small --operation write --plot cmp.pdf
```

Both formats are MiB/s, so no unit conversion is needed. Compare only like with like: same board, same operation,
same filesystem and free space. Exact equality is not expected; look for a *consistent* offset across points.

## Development

```bash
pip install -e '.[dev]'
python -m unittest discover -s tests -t .      # or: pytest
```

The tests cover config validation, that the generated FIO command lines equal the original Bash commands,
JSON parsing/validation, and the full runner (dry-run, failures, `--keep-going`, partial results,
overwrite protection, locking, memory pre-check) using `tests/fake_fio.py`, a stand-in that mimics FIO's JSON.

## Layout

```text
serenity_bench/
├── cli.py  config.py  runner.py
├── storage/   benchmark.py (experiments, pre-flight, one measurement)
│              fio.py (command builder, subprocess, JSON parsing)   results.py (CSV/JSON/summary)
└── utils/     system.py (mounts, devices, locking)   logging.py
```
Network benchmarks can later be added as `serenity_bench/network/` plus a `network` sub-command in `cli.py`,
reusing config loading, logging, repetitions, error handling and the results writer.
