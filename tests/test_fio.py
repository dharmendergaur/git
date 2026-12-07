import json
import sys
import unittest
from pathlib import Path

from serenity_bench.config import SyncOptions
from serenity_bench.storage import fio
from serenity_bench.storage.fio import FioJob, build_command, parse_fio_output

F = "/data/testfile"


def job(op="read", size=100, bs=1, engine="sync", depth=1, gtod=1, sync=SyncOptions()):
    return FioJob(op, size, bs, F, engine, depth, 1, 1, gtod, sync)


def fio_json(op="read", io_bytes=100 * 2**20, bw=500 * 2**20, runtime=200, error=0, levels=None):
    empty = {"io_bytes": 0, "bw_bytes": 0, "runtime": 0}
    sec = {"io_bytes": io_bytes, "bw_bytes": bw, "runtime": runtime}
    return json.dumps({"jobs": [{"error": error, "iodepth_level": levels or {"1": 100.0},
                                 "read": sec if op == "read" else empty,
                                 "write": sec if op == "write" else empty}]})


class CommandTests(unittest.TestCase):
    """Commands must equal the original Bash commands (plus explicit iodepth and JSON output)."""

    def strip(self, cmd):  # remove the two intentional differences
        return [c for c in cmd if not c.startswith(("--iodepth=1", "--output-format"))]

    def test_experiment_a_read(self):
        expected = ["fio", "--name=testfile", "--size=100m", f"--filename={F}", "--rw=read", "--bs=1m",
                    "--numjobs=1", "--ioengine=sync", "--gtod_reduce=1", "--zero_buffers=1", "--direct=1"]
        self.assertEqual(self.strip(build_command("fio", job())), expected)

    def test_experiment_a_write(self):
        cmd = build_command("fio", job("write", sync=SyncOptions(fdatasync=1)))
        expected = ["fio", "--name=testfile", "--size=100m", f"--filename={F}", "--rw=write", "--bs=1m",
                    "--numjobs=1", "--ioengine=sync", "--gtod_reduce=1", "--zero_buffers=1", "--direct=1",
                    "--fdatasync=1"]
        self.assertEqual(self.strip(cmd), expected)

    def test_experiment_b_block_equals_data(self):
        cmd = build_command("fio", job("write", size=210, bs=210, sync=SyncOptions(fdatasync=1)))
        self.assertIn("--size=210m", cmd)
        self.assertIn("--bs=210m", cmd)

    def test_experiment_c_write(self):
        cmd = build_command("fio", job("write", 512, 64, "libaio", 32, gtod=0))
        expected = ["fio", "--name=testfile", "--size=512m", f"--filename={F}", "--rw=write", "--bs=64m",
                    "--numjobs=1", "--ioengine=libaio", "--iodepth=32", "--zero_buffers=1", "--direct=1",
                    "--output-format=json"]
        self.assertEqual(cmd, expected)

    def test_sync_options_not_applied_to_reads_and_distinct(self):
        cmd = build_command("fio", job("write", sync=SyncOptions(fdatasync=0, fsync=4, end_fsync=1)))
        self.assertIn("--fsync=4", cmd)
        self.assertIn("--end_fsync=1", cmd)
        self.assertFalse([c for c in cmd if c.startswith("--fdatasync")])

    def test_dd_command_matches_original(self):
        bs = "1m" if sys.platform == "darwin" else "1M"   # BSD dd (macOS) wants lowercase
        self.assertEqual(fio.format_command(fio.dd_command(Path(F), 100)),
                         f"dd if=/dev/zero of=/data/testfile bs={bs} count=100 conv=fsync")


class ParseTests(unittest.TestCase):
    def test_ok_converts_units(self):
        r = parse_fio_output(fio_json(), job())
        self.assertEqual(r.status, fio.OK)
        self.assertAlmostEqual(r.speed_mibps, 500.0)
        self.assertAlmostEqual(r.time_s, 0.2)

    def test_tolerates_text_before_json(self):
        self.assertEqual(parse_fio_output("fio: warning\n" + fio_json(), job()).status, fio.OK)

    def test_write_uses_write_section(self):
        self.assertEqual(parse_fio_output(fio_json("write"), job("write")).status, fio.OK)
        self.assertEqual(parse_fio_output(fio_json("write"), job("read")).status, fio.INVALID)

    def test_incomplete_io_is_invalid(self):
        r = parse_fio_output(fio_json(io_bytes=50 * 2**20), job())
        self.assertEqual(r.status, fio.INVALID)
        self.assertIn("incomplete", r.error)

    def test_job_error_is_failed(self):
        self.assertEqual(parse_fio_output(fio_json(error=5), job()).status, fio.FAILED)

    def test_zero_runtime_is_invalid(self):
        self.assertEqual(parse_fio_output(fio_json(runtime=0), job()).status, fio.INVALID)

    def test_garbage(self):
        self.assertEqual(parse_fio_output("nope", job()).status, fio.INVALID)
        self.assertEqual(parse_fio_output("{broken", job()).status, fio.INVALID)
        self.assertEqual(parse_fio_output('{"jobs": []}', job()).status, fio.INVALID)

    def test_observed_iodepth_bucket(self):
        r = parse_fio_output(fio_json(levels={"1": 3.0, "16": 10.0, "32": 87.0, ">=64": 0.0}), job())
        self.assertEqual(r.iodepth_max_observed, 32)
        r = parse_fio_output(fio_json(levels={"1": 100.0}), job())
        self.assertEqual(r.iodepth_max_observed, 1)


if __name__ == "__main__":
    unittest.main()
