"""Result files (CSV / JSON / raw FIO output) and summary statistics."""
import csv
import json
import os
import statistics
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

# First nine columns are the standard layout; the rest record the exact FIO setup.
CSV_COLUMNS = [
    "board", "profile", "operation", "data_size_MB", "block_size_MB", "run",
    "time_s", "speed_MBps", "status",
    "ioengine", "iodepth", "iodepth_max_observed", "direct", "zero_buffers",
    "gtod_reduce", "fdatasync", "fsync", "end_fsync", "io_bytes", "error", "fio_command",
]


class ResultWriter:
    """Writes into results/<board>/<YYYY-MM-DD_HHMMSS>/.

    CSV rows and raw FIO JSON are written as each run finishes, so a crash or
    Ctrl-C never loses earlier measurements.
    """

    def __init__(self, base_dir: Path, board: str, started: datetime,
                 formats: Sequence[str], save_raw: bool):
        stamp = started.strftime("%Y-%m-%d_%H%M%S")
        parent = Path(base_dir) / board
        parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(1, 100):  # never reuse or overwrite an existing results directory
            candidate = parent / (stamp if attempt == 1 else f"{stamp}_{attempt}")
            try:
                candidate.mkdir()
            except FileExistsError:
                continue
            self.dir = candidate
            break
        else:  # pragma: no cover
            raise FileExistsError(f"could not create a unique results directory under {parent}")
        self.formats = tuple(formats)
        self.save_raw = save_raw
        self.rows: List[Dict[str, Any]] = []

    @property
    def log_path(self) -> Path:
        return self.dir / "benchmark.log"

    def add_row(self, row: Dict[str, Any], raw: Optional[Dict[str, Any]] = None) -> None:
        self.rows.append(row)
        if "csv" in self.formats:
            path = self.dir / f"{row['profile']}_{row['operation']}.csv"
            new = not path.exists()
            with open(path, "a", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
                if new:
                    writer.writeheader()
                writer.writerow(row)
        if raw is not None and self.save_raw:
            raw_dir = self.dir / "raw"
            raw_dir.mkdir(exist_ok=True)
            name = (f"{row['profile']}_{row['operation']}_d{row['data_size_MB']}"
                    f"_b{row['block_size_MB']}_run{int(row['run']):02d}.json")
            self.write_json(raw_dir / name, raw)

    @staticmethod
    def write_json(path: Path, obj: Any) -> None:
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=2, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, path)

    def write_metadata(self, metadata: Dict[str, Any]) -> None:
        self.write_json(self.dir / "metadata.json", metadata)

    def finalize(self, summary: Dict[str, Any]) -> None:
        self.write_json(self.dir / "summary.json", summary)
        if "json" in self.formats:
            self.write_json(self.dir / "results.json", self.rows)


# ------------------------------------------------------------------ summary
def _stats(values: List[float]) -> Optional[Dict[str, Any]]:
    if not values:
        return None
    return {
        "mean": round(statistics.mean(values), 3),
        "median": round(statistics.median(values), 3),
        "stdev": round(statistics.stdev(values), 3) if len(values) > 1 else None,  # sample stdev
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def summarise(rows: Iterable[Dict[str, Any]], block_sweep_profiles: Sequence[str] = ()) -> Dict[str, Any]:
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for r in rows:
        key = (r["profile"], r["operation"], r["data_size_MB"], r["block_size_MB"])
        groups.setdefault(key, []).append(r)

    entries = []
    for (profile, op, data, block), rs in groups.items():
        ok = [r for r in rs if r["status"] == "ok"]
        entries.append({
            "profile": profile, "operation": op,
            "data_size_MB": data, "block_size_MB": block,
            "runs_ok": len(ok),
            "runs_failed": sum(1 for r in rs if r["status"] not in ("ok", "skipped")),
            "runs_skipped": sum(1 for r in rs if r["status"] == "skipped"),
            "speed_MBps": _stats([float(r["speed_MBps"]) for r in ok]),
            "time_s": _stats([float(r["time_s"]) for r in ok]),
        })

    best: Dict[str, Dict[str, Any]] = {}
    for e in entries:
        if e["profile"] in block_sweep_profiles and e["speed_MBps"]:
            slot = best.setdefault(f"{e['profile']}_{e['operation']}", {})
            if not slot or e["speed_MBps"]["mean"] > slot["mean_speed_MBps"]:
                best[f"{e['profile']}_{e['operation']}"] = {
                    "block_size_MB": e["block_size_MB"],
                    "mean_speed_MBps": e["speed_MBps"]["mean"],
                }

    return {
        "totals": {
            "runs_ok": sum(e["runs_ok"] for e in entries),
            "runs_failed": sum(e["runs_failed"] for e in entries),
            "runs_skipped": sum(e["runs_skipped"] for e in entries),
        },
        "best_block_size": best,
        "groups": entries,
        "units": {"speed_MBps": "MiB/s (1 MiB = 1048576 bytes)", "time_s": "seconds"},
    }


def _fmt(stats: Optional[Dict[str, Any]], key: str) -> str:
    if not stats or stats.get(key) is None:
        return "-"
    return f"{stats[key]:.2f}"


def format_summary(summary: Dict[str, Any]) -> str:
    """Terminal table. Throughput columns are MiB/s."""
    header = (f"{'profile':<17}{'op':<6}{'data MiB':>9}{'bs MiB':>8}{'ok/fail':>9}"
              f"{'mean':>10}{'median':>10}{'stdev':>9}{'min':>10}{'max':>10}")
    lines = ["", "Summary (throughput in MiB/s)", header, "-" * len(header)]
    for e in summary["groups"]:
        s = e["speed_MBps"]
        lines.append(
            f"{e['profile']:<17}{e['operation']:<6}{e['data_size_MB']:>9}{e['block_size_MB']:>8}"
            f"{str(e['runs_ok']) + '/' + str(e['runs_failed']):>9}"
            f"{_fmt(s, 'mean'):>10}{_fmt(s, 'median'):>10}{_fmt(s, 'stdev'):>9}"
            f"{_fmt(s, 'min'):>10}{_fmt(s, 'max'):>10}"
        )
    for name, b in summary["best_block_size"].items():
        lines.append(f"Best block size for {name}: {b['block_size_MB']} MiB "
                     f"({b['mean_speed_MBps']:.2f} MiB/s mean)")
    t = summary["totals"]
    lines.append(f"Runs: {t['runs_ok']} successful, {t['runs_failed']} failed, {t['runs_skipped']} skipped")
    return "\n".join(lines)
