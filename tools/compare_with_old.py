#!/usr/bin/env python3
"""Compare serenity-bench results with CSVs from the old Bash scripts.

Both formats hold MiB/s (the old scripts divided KiB/s by 1024), so the two are
compared as they are. Points are matched on (data size, block size).

Usage (from the repo root):

    python tools/compare_with_old.py \
        --old block/block_s116_data.csv \
        --new results/serenity-s1-0116/2026-12-06_120000 \
        --profile block_sweep --operation write

--new may be a results directory (the file <profile>_<operation>.csv is used)
or a single CSV file. Needs pandas (matplotlib only for --plot).

In a notebook:  from compare_with_old import load_old, load_new, summarise, compare
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

KEYS = ["data_size_mib", "block_size_mib"]
MIB_TO_MB = 1.048576


def _read(path):
    df = pd.read_csv(path)
    df.columns = [c.strip().lower() for c in df.columns]   # Time_s -> time_s
    needed = {"data_size_mb", "block_size_mb", "time_s", "speed_mbps"}
    missing = needed - set(df.columns)
    if missing:
        raise SystemExit("%s: missing column(s) %s (found: %s)"
                         % (path, sorted(missing), list(df.columns)))
    return df


def _tidy(df):
    """Common column names. Despite their '_MB' names, all of these are MiB / MiB/s."""
    out = pd.DataFrame({
        "data_size_mib": pd.to_numeric(df["data_size_mb"], errors="coerce"),
        "block_size_mib": pd.to_numeric(df["block_size_mb"], errors="coerce"),
        "time_s": pd.to_numeric(df["time_s"], errors="coerce"),
        "speed_mibps": pd.to_numeric(df["speed_mbps"], errors="coerce"),
    })
    return out.dropna()


def load_old(path):
    return _tidy(_read(path))


def load_new(path, profile=None, operation=None):
    """Load new-framework results; only rows with status == ok are kept."""
    p = Path(path)
    if p.is_dir():
        if not (profile and operation):
            raise SystemExit("--profile and --operation are required when --new is a directory")
        p = p / ("%s_%s.csv" % (profile, operation))
    if not p.exists():
        raise SystemExit("not found: %s" % p)
    df = _read(p)
    if "status" in df.columns:
        bad = df[df["status"] != "ok"]
        if len(bad):
            print("note: ignoring %d non-ok row(s) in %s (%s)"
                  % (len(bad), p.name, ", ".join(sorted(set(bad["status"])))))
        df = df[df["status"] == "ok"]
    return _tidy(df)


def summarise(df):
    """One row per (data size, block size): count, mean/std/min/max speed, mean time."""
    return (df.groupby(KEYS)
              .agg(n=("speed_mibps", "size"),
                   speed_mean=("speed_mibps", "mean"),
                   speed_std=("speed_mibps", "std"),
                   speed_min=("speed_mibps", "min"),
                   speed_max=("speed_mibps", "max"),
                   time_mean=("time_s", "mean"))
              .reset_index())


def compare(old_s, new_s, tol_pct=15.0, nsigma=2.0):
    """Merge the two summaries and give each point a verdict.

    A point is OK if the new mean is within +-tol_pct of the old mean, OR within
    nsigma x the larger run-to-run standard deviation of the two (noisy points
    should not be flagged just because they are noisy).
    """
    m = old_s.merge(new_s, on=KEYS, how="outer", suffixes=("_old", "_new"), indicator=True)
    m["speed_diff_pct"] = (m["speed_mean_new"] - m["speed_mean_old"]) / m["speed_mean_old"] * 100
    m["time_diff_pct"] = (m["time_mean_new"] - m["time_mean_old"]) / m["time_mean_old"] * 100
    spread = m[["speed_std_old", "speed_std_new"]].fillna(0).max(axis=1)
    within_tol = m["speed_diff_pct"].abs() <= tol_pct
    within_noise = (m["speed_mean_new"] - m["speed_mean_old"]).abs() <= nsigma * spread

    def verdict(i):
        side = m.at[i, "_merge"]
        if side == "left_only":
            return "only in old"
        if side == "right_only":
            return "only in new"
        return "OK" if (within_tol[i] or within_noise[i]) else "DIFFERENT"

    m["verdict"] = [verdict(i) for i in m.index]
    return m.drop(columns="_merge").sort_values(KEYS).reset_index(drop=True)


def report(cmp_df, tol_pct):
    matched = cmp_df[~cmp_df["verdict"].str.startswith("only")]
    shown = matched[KEYS + ["n_old", "n_new", "speed_mean_old", "speed_mean_new",
                            "speed_diff_pct", "speed_std_old", "speed_std_new",
                            "time_mean_old", "time_mean_new", "verdict"]].copy()
    shown[["n_old", "n_new"]] = shown[["n_old", "n_new"]].astype(int)  # matched rows have both
    with pd.option_context("display.width", 200, "display.max_columns", 30,
                           "display.float_format", "{:.2f}".format):
        print("\nMatched points (speeds in MiB/s, times in s):")
        print(shown.to_string(index=False))
    counts = cmp_df["verdict"].value_counts()
    print("\nSummary: %s" % ", ".join("%d %s" % (v, k) for k, v in counts.items()))
    if len(matched):
        med = matched["speed_diff_pct"].median()
        print("Median speed difference (new vs old): %+.1f%%" % med)
        if abs(med) > tol_pct / 2:
            print("  -> a consistent offset like this points to a methodology/system difference,")
            print("     not random noise. Check the notes in the README.")
    for side, label in (("only in old", "old only"), ("only in new", "new only")):
        pts = cmp_df[cmp_df["verdict"] == side]
        if len(pts):
            lst = ", ".join("(%g,%g)" % (a, b) for a, b in zip(pts["data_size_mib"], pts["block_size_mib"]))
            print("Points in %s (data MiB, block MiB): %s" % (label, lst))


def plot(old_s, new_s, out, in_mb=False):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    try:
        import mplhep
        plt.style.use(mplhep.style.CMS)
    except ImportError:
        pass
    both = pd.concat([old_s, new_s])
    xcol = "block_size_mib" if both["block_size_mib"].nunique() > both["data_size_mib"].nunique() \
        else "data_size_mib"
    k = MIB_TO_MB if in_mb else 1.0
    unit = "MB" if in_mb else "MiB"
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(9, 10), sharex=True)
    for label, s in (("old (Bash)", old_s), ("new (serenity-bench)", new_s)):
        s = s.sort_values(xcol)
        a1.errorbar(s[xcol] * k, s["speed_mean"] * k, yerr=s["speed_std"].fillna(0) * k,
                    marker="o", linewidth=2, capsize=3, label=label)
        a2.plot(s[xcol] * k, s["time_mean"], marker="s", linewidth=2, label=label)
    a1.set_ylabel("Bandwidth (%s/s)" % unit)
    a2.set_ylabel("Time (s)")
    a2.set_xlabel("%s (%s)" % ("Block size" if xcol == "block_size_mib" else "Data size", unit))
    for a in (a1, a2):
        a.grid(True, alpha=0.3)
    a1.legend()
    fig.tight_layout()
    fig.savefig(out, bbox_inches="tight")
    print("plot written to %s" % out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--old", required=True, help="CSV from the old Bash scripts")
    ap.add_argument("--new", required=True, help="results directory or CSV from serenity-bench")
    ap.add_argument("--profile", help="profile name (when --new is a directory)")
    ap.add_argument("--operation", choices=["read", "write"], help="operation (when --new is a directory)")
    ap.add_argument("--data-size", type=float, help="only compare this data size (MiB), e.g. 512")
    ap.add_argument("--tol", type=float, default=15.0, help="accepted difference of the means, percent (default 15)")
    ap.add_argument("--plot", metavar="FILE", help="also write an old-vs-new plot (pdf/png)")
    ap.add_argument("--mb", action="store_true", help="plot in MB instead of MiB (x1.048576, as in the old notebook)")
    args = ap.parse_args(argv)

    old = load_old(args.old)
    new = load_new(args.new, args.profile, args.operation)
    if args.data_size is not None:
        old = old[old["data_size_mib"].round(6) == round(args.data_size, 6)]
        new = new[new["data_size_mib"].round(6) == round(args.data_size, 6)]
    if old.empty or new.empty:
        raise SystemExit("no data left to compare (old rows: %d, new rows: %d)" % (len(old), len(new)))

    old_s, new_s = summarise(old), summarise(new)
    result = compare(old_s, new_s, args.tol)
    report(result, args.tol)
    if args.plot:
        plot(old_s, new_s, args.plot, args.mb)
    return 0 if not (result["verdict"] == "DIFFERENT").any() else 1


if __name__ == "__main__":
    sys.exit(main())
