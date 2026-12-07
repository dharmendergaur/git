"""End-to-end tests of the runner using tests/fake_fio.py instead of real fio."""
import csv
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from serenity_bench import runner
from serenity_bench.config import parse_config
from serenity_bench.storage import fio as fio_mod
from serenity_bench.utils import system
from serenity_bench.utils.logging import close_handlers

FAKE = str(Path(__file__).resolve().parent / "fake_fio.py")


def make_cfg(tmp, **storage_over):
    storage = {
        "test_dir": str(Path(tmp) / "ssd"),
        "repetitions": 2,
        "allow_tmpfs": True,       # the sandbox may not be a real SSD
        "free_space_margin_mb": 1,
        "fio": {"binary": FAKE},
        "profiles": {
            "small": {"data_sizes_mb": [2, 3], "block_size_mb": 1, "ioengine": "sync", "gtod_reduce": 1},
            "sweep": {"data_size_mb": 4, "block_sizes_mb": [1, 2, 4], "ioengine": "libaio", "iodepth": 8,
                      "write_sync": {"fdatasync": 0}},
            "equal": {"enabled": False, "data_sizes_mb": [2], "block_size_equals_data_size": True,
                      "ioengine": "sync"},
        },
        "output": {"directory": str(Path(tmp) / "results")},
    }
    storage.update(storage_over)
    (Path(tmp) / "ssd").mkdir(exist_ok=True)
    return parse_config({"board": {"name": "test-board"}, "storage": storage})


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = self._tmp.name
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(close_handlers)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("FAKE_FIO_FAIL_SIZE_MB", None)
        os.environ.pop("FAKE_FIO_SHORT_SIZE_MB", None)

    def run_dir(self):
        runs = sorted((Path(self.tmp) / "results" / "test-board").iterdir())
        self.assertEqual(len(runs), 1)
        return runs[0]

    @staticmethod
    def rows(path):
        with open(path, newline="") as fh:
            return list(csv.DictReader(fh))

    # ------------------------------------------------------------------
    def test_full_run_writes_all_outputs(self):
        cfg = make_cfg(self.tmp)
        code = runner.run_storage(cfg, ["small", "sweep"], ["read", "write"])
        self.assertEqual(code, 0)
        d = self.run_dir()
        for name in ("metadata.json", "summary.json", "results.json", "benchmark.log",
                     "small_read.csv", "small_write.csv", "sweep_read.csv", "sweep_write.csv"):
            self.assertTrue((d / name).exists(), name)
        small = self.rows(d / "small_read.csv")
        self.assertEqual(len(small), 4)                                  # 2 sizes x 2 reps
        self.assertEqual(list(small[0])[:9], ["board", "profile", "operation", "data_size_MB",
                         "block_size_MB", "run", "time_s", "speed_MBps", "status"])
        self.assertTrue(all(r["status"] == "ok" for r in small))
        self.assertIn("--rw=read", small[0]["fio_command"])
        # fake timing: 10 + size + 40/bs ms -> 2 MiB at bs=1 takes 52 ms
        self.assertAlmostEqual(float(small[0]["time_s"]), 0.052)
        self.assertAlmostEqual(float(small[0]["speed_MBps"]), 2 * 1000 / 52, places=1)
        self.assertEqual(len(self.rows(d / "sweep_write.csv")), 6)       # 3 block sizes x 2 reps
        self.assertEqual(self.rows(d / "sweep_write.csv")[0]["iodepth_max_observed"], "8")
        self.assertEqual(len(list((d / "raw").glob("*.json"))), 4 + 4 + 6 + 6)
        meta = json.loads((d / "metadata.json").read_text())
        self.assertEqual(meta["status"], "completed")
        self.assertEqual(meta["board"], "test-board")
        self.assertIn("fio-3.36-fake", meta["storage"]["fio_version"])
        self.assertTrue(any("dd if=/dev/zero" in c for e in meta["commands"] for c in e["commands"]))
        summary = json.loads((d / "summary.json").read_text())
        self.assertEqual(summary["totals"], {"runs_ok": 20, "runs_failed": 0, "runs_skipped": 0})
        self.assertIn("sweep_read", summary["best_block_size"])
        self.assertEqual(summary["best_block_size"]["sweep_read"]["block_size_MB"], 4)  # fastest in fake
        # scratch file cleaned up, lock released
        self.assertEqual([p.name for p in (Path(self.tmp) / "ssd").iterdir()], [])

    def test_dry_run_creates_nothing(self):
        cfg = make_cfg(self.tmp)
        self.assertEqual(runner.run_storage(cfg, ["small"], ["read", "write"], dry_run=True), 0)
        self.assertFalse((Path(self.tmp) / "results").exists())
        self.assertEqual(list((Path(self.tmp) / "ssd").iterdir()), [])

    def test_failure_stops_but_keeps_partial_results(self):
        os.environ["FAKE_FIO_FAIL_SIZE_MB"] = "3"
        cfg = make_cfg(self.tmp)
        code = runner.run_storage(cfg, ["small"], ["write"])
        self.assertEqual(code, 1)
        d = self.run_dir()
        rows = self.rows(d / "small_write.csv")
        self.assertEqual([r["status"] for r in rows], ["ok", "ok", "failed"])   # stopped at first failure
        self.assertIn("simulated failure", rows[-1]["error"])
        self.assertEqual(json.loads((d / "metadata.json").read_text())["status"], "aborted")
        self.assertEqual(json.loads((d / "summary.json").read_text())["totals"]["runs_ok"], 2)

    def test_keep_going_continues_and_reports(self):
        os.environ["FAKE_FIO_FAIL_SIZE_MB"] = "2"
        cfg = make_cfg(self.tmp)
        code = runner.run_storage(cfg, ["small"], ["read", "write"], keep_going=True)
        self.assertEqual(code, 1)
        d = self.run_dir()
        statuses = [r["status"] for r in self.rows(d / "small_read.csv")]
        self.assertEqual(statuses, ["failed", "failed", "ok", "ok"])
        self.assertEqual(len(self.rows(d / "small_write.csv")), 4)
        totals = json.loads((d / "summary.json").read_text())["totals"]
        self.assertEqual((totals["runs_ok"], totals["runs_failed"]), (4, 4))
        self.assertEqual(json.loads((d / "metadata.json").read_text())["status"], "completed")

    def test_incomplete_io_is_flagged_invalid(self):
        os.environ["FAKE_FIO_SHORT_SIZE_MB"] = "2"
        cfg = make_cfg(self.tmp)
        runner.run_storage(cfg, ["small"], ["write"], keep_going=True)
        rows = self.rows(self.run_dir() / "small_write.csv")
        self.assertEqual(rows[0]["status"], "invalid")
        self.assertIn("incomplete", rows[0]["error"])
        self.assertEqual(rows[0]["speed_MBps"], "")

    def test_refuses_to_overwrite_existing_file(self):
        cfg = make_cfg(self.tmp)
        precious = cfg.test_path
        precious.write_text("important")
        self.assertEqual(runner.run_storage(cfg, ["small"], ["write"]), 1)
        self.assertEqual(precious.read_text(), "important")
        self.assertFalse((Path(self.tmp) / "results" / "test-board").exists() and
                         any((Path(self.tmp) / "results" / "test-board").iterdir()))

    def test_missing_fio_and_missing_dir(self):
        cfg = make_cfg(self.tmp, fio={"binary": "definitely-not-fio"})
        self.assertEqual(runner.run_storage(cfg, ["small"], ["write"]), 1)
        cfg = make_cfg(self.tmp, test_dir=str(Path(self.tmp) / "nope"))
        self.assertEqual(runner.run_storage(cfg, ["small"], ["write"]), 1)

    def test_insufficient_disk_space(self):
        cfg = make_cfg(self.tmp, free_space_margin_mb=10**9)
        self.assertEqual(runner.run_storage(cfg, ["small"], ["write"]), 1)

    def test_tmpfs_refused_unless_allowed(self):
        fake_mount = {"source": "tmpfs", "target": "/tmp", "fstype": "tmpfs", "options": "rw"}
        with mock.patch.object(system, "mount_info", return_value=fake_mount):
            cfg = make_cfg(self.tmp, allow_tmpfs=False)
            self.assertEqual(runner.run_storage(cfg, ["small"], ["write"]), 1)
            cfg = make_cfg(self.tmp, allow_tmpfs=True)
            self.assertEqual(runner.run_storage(cfg, ["small"], ["write"], dry_run=False), 0)

    def test_second_instance_is_locked_out(self):
        cfg = make_cfg(self.tmp)
        with system.exclusive_lock(cfg.test_dir):
            self.assertEqual(runner.run_storage(cfg, ["small"], ["write"]), 1)
        self.assertEqual(runner.run_storage(cfg, ["small"], ["write"]), 0)  # released afterwards

    def test_memory_precheck_skip_mode(self):
        cfg = make_cfg(self.tmp, memory_check="skip")
        with mock.patch.object(system, "available_memory_mb", return_value=16.0):   # 16 MiB "RAM"
            code = runner.run_storage(cfg, ["sweep"], ["write"])
        self.assertEqual(code, 0)
        rows = {r["block_size_MB"]: r["status"] for r in self.rows(self.run_dir() / "sweep_write.csv")}
        self.assertEqual(rows, {"1": "ok", "2": "skipped", "4": "skipped"})   # 2 MiB x depth 8 = 16 MiB > 80%

    def test_read_file_created_once_per_data_size_and_reused(self):
        cfg = make_cfg(self.tmp)
        with mock.patch.object(fio_mod, "prepare_file", wraps=fio_mod.prepare_file) as dd:
            runner.run_storage(cfg, ["small"], ["read"])          # sizes 2, 3 x 2 reps
            self.assertEqual([c[0][1] for c in dd.call_args_list], [2, 3])
        with mock.patch.object(fio_mod, "prepare_file", wraps=fio_mod.prepare_file) as dd:
            runner.run_storage(cfg, ["sweep"], ["read"])          # 3 block sizes x 2 reps, one 4 MiB file
            self.assertEqual([c[0][1] for c in dd.call_args_list], [4])

    def test_wrong_size_read_file_is_recreated(self):
        cfg = make_cfg(self.tmp)
        case = runner.benchmark.Case("small", "read", 2, 1)
        self.assertEqual(runner.benchmark.ensure_read_file(cfg, case)[0], None)
        cfg.test_path.write_bytes(b"short")                       # corrupt it
        err, dd = runner.benchmark.ensure_read_file(cfg, case)
        self.assertIsNone(err)
        self.assertIsNotNone(dd)                                   # dd ran again
        self.assertEqual(cfg.test_path.stat().st_size, 2 * 1024 * 1024)
        runner.benchmark.cleanup(cfg)
        self.assertFalse(cfg.test_path.exists())

    def test_direct_io_probe_on_macos(self):
        """macOS has no O_DIRECT: the probe must use F_NOCACHE instead of giving up."""
        import fcntl
        with mock.patch.object(system.os, "O_DIRECT", None, create=True), \
             mock.patch.object(system.sys, "platform", "darwin"), \
             mock.patch.object(fcntl, "F_NOCACHE", 48, create=True), \
             mock.patch.object(fcntl, "fcntl", return_value=0) as call:
            ok, msg = system.supports_direct_io(Path(self.tmp))
        self.assertTrue(ok, msg)
        self.assertEqual(call.call_args[0][1:], (48, 1))
        with mock.patch.object(system.os, "O_DIRECT", None, create=True), \
             mock.patch.object(system.sys, "platform", "linux"):
            self.assertFalse(system.supports_direct_io(Path(self.tmp))[0])

    def _removals(self, **write_over):
        ops = {"write": dict({"file_mode": "reuse"}, **write_over)}
        cfg = make_cfg(self.tmp, operations=ops)
        with mock.patch.object(runner.benchmark, "_remove", wraps=runner.benchmark._remove) as rm:
            runner.run_storage(cfg, ["small"], ["write"])       # 2 sizes x 2 reps = 4 runs
        return rm.call_count

    def test_write_file_mode_reuse_keeps_file_between_runs(self):
        self.assertEqual(self._removals(file_mode="reuse"), 1)   # only the final cleanup

    def test_write_file_mode_fresh_deletes_around_every_run(self):
        self.assertEqual(self._removals(file_mode="fresh"), 4 * 2 + 1)

    def test_bad_file_mode_rejected(self):
        with self.assertRaises(Exception):
            make_cfg(self.tmp, operations={"write": {"file_mode": "sometimes"}})

    def test_file_mode_flag_end_to_end_via_cli(self):
        import contextlib, io
        from serenity_bench import cli
        cfg = make_cfg(self.tmp)
        yaml_path = Path(self.tmp) / "cfg.yaml"
        import yaml as _yaml
        yaml_path.write_text(_yaml.safe_dump({"board": {"name": "test-board"}, "storage": {
            "test_dir": str(cfg.test_dir), "allow_tmpfs": True,
            "fio": {"binary": FAKE},
            "profiles": {"small": {"data_sizes_mb": [2], "block_size_mb": 1, "ioengine": "sync"}}}}))
        for flag, expected in ((None, "reuse"), ("fresh", "fresh"), ("reuse", "reuse")):
            argv = ["storage", "--profile", "small", "--operation", "write", "--config", str(yaml_path), "--dry-run"]
            if flag:
                argv += ["--file-mode", flag]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(argv), 0)
            self.assertIn("Write file mode: " + expected, out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):   # argparse rejects bad values
            cli.main(["storage", "--all", "--file-mode", "sometimes", "--config", str(yaml_path)])

    def test_selection_rules(self):
        cfg = make_cfg(self.tmp)
        self.assertEqual(runner.select_profiles(cfg, None, True), ["small", "sweep"])   # disabled one excluded
        self.assertEqual(runner.select_profiles(cfg, ["equal"], False), ["equal"])      # explicit works
        self.assertEqual(runner.select_operations(cfg, "read"), ["read"])
        self.assertEqual(runner.select_operations(cfg, None), ["read", "write"])


if __name__ == "__main__":
    unittest.main()
