import copy
import unittest
from pathlib import Path

import yaml

from serenity_bench.config import ConfigError, load_config, parse_config

DEFAULT = Path(__file__).resolve().parent.parent / "configs" / "storage.yaml"


def raw():
    return yaml.safe_load(DEFAULT.read_text())


class DefaultConfigTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config(DEFAULT)

    def test_profiles_match_original_methodology(self):
        p = self.cfg.profiles
        self.assertEqual(p["small"].data_sizes_mb, tuple(range(10, 101, 10)))
        self.assertEqual(p["large"].data_sizes_mb, tuple(range(50, 1051, 100)))
        self.assertEqual(p["equal_size_block"].data_sizes_mb, tuple(range(10, 500, 50)))  # seq 10 50 500
        self.assertEqual(p["block_sweep"].block_sizes_mb, (1, 2, 4, 8, 16, 32, 64, 128, 256, 512))
        self.assertEqual(p["block_sweep"].data_size_mb, 512)
        self.assertFalse(p["equal_size_block"].enabled)
        self.assertEqual(self.cfg.repetitions, 10)

    def test_sync_defaults_preserve_original_commands(self):
        self.assertEqual(self.cfg.profiles["small"].write_sync.fdatasync, 1)
        self.assertEqual(self.cfg.profiles["block_sweep"].write_sync.fdatasync, 0)


class ValidationTests(unittest.TestCase):
    def test_unknown_key_is_rejected(self):
        r = raw()
        r["storage"]["profiles"]["small"]["iodpeth"] = 4
        with self.assertRaisesRegex(ConfigError, "iodpeth"):
            parse_config(r)

    def test_missing_board(self):
        r = raw()
        del r["board"]
        with self.assertRaisesRegex(ConfigError, "board.name"):
            parse_config(r)

    def test_bad_board_name(self):
        with self.assertRaises(ConfigError):
            parse_config(raw(), board="../evil")

    def test_missing_test_dir(self):
        r = raw()
        del r["storage"]["test_dir"]
        with self.assertRaisesRegex(ConfigError, "test_dir"):
            parse_config(r)

    def test_test_file_must_be_plain_name(self):
        r = raw()
        r["storage"]["test_file"] = "../x"
        with self.assertRaisesRegex(ConfigError, "test_file"):
            parse_config(r)

    def test_block_larger_than_data(self):
        r = raw()
        r["storage"]["profiles"]["block_sweep"]["block_sizes_mb"] = [1, 1024]
        with self.assertRaisesRegex(ConfigError, "exceed"):
            parse_config(r)

    def test_ambiguous_profile_shape(self):
        r = raw()
        r["storage"]["profiles"]["small"]["block_sizes_mb"] = [1]
        with self.assertRaises(ConfigError):
            parse_config(r)

    def test_non_integer_sizes(self):
        r = raw()
        r["storage"]["profiles"]["small"]["data_sizes_mb"] = [10, "20"]
        with self.assertRaises(ConfigError):
            parse_config(r)

    def test_file_mode_cli_override(self):
        self.assertEqual(parse_config(raw()).operations["write"].file_mode, "reuse")          # YAML default
        self.assertEqual(parse_config(raw(), file_mode="fresh").operations["write"].file_mode, "fresh")
        r = raw(); r["storage"]["operations"]["write"]["file_mode"] = "fresh"
        self.assertEqual(parse_config(r, file_mode="reuse").operations["write"].file_mode, "reuse")  # CLI wins
        with self.assertRaisesRegex(ConfigError, "file_mode"):
            parse_config(raw(), file_mode="sometimes")
        r = raw(); r["storage"]["operations"] = None                                           # no operations section
        self.assertEqual(parse_config(r, file_mode="fresh").operations["write"].file_mode, "fresh")

    def test_bad_repetitions(self):
        r = raw()
        r["storage"]["repetitions"] = 0
        with self.assertRaises(ConfigError):
            parse_config(r)


class OverrideTests(unittest.TestCase):
    def test_cli_overrides_win(self):
        cfg = parse_config(raw(), board="serenity-s1-0094", repetitions=3,
                           test_dir="/mnt/x", output_dir="out", allow_tmpfs=True)
        self.assertEqual((cfg.board, cfg.repetitions, str(cfg.test_dir), str(cfg.output_dir), cfg.allow_tmpfs),
                         ("serenity-s1-0094", 3, "/mnt/x", "out", True))

    def test_board_overrides_are_merged(self):
        r = raw()
        r["board_overrides"] = {"serenity-s1-0094": {"storage": {
            "test_dir": "/mnt/nvme", "repetitions": 5,
            "profiles": {"small": {"data_sizes_mb": [10, 20]}}}}}
        cfg = parse_config(r, board="serenity-s1-0094")
        self.assertEqual(str(cfg.test_dir), "/mnt/nvme")
        self.assertEqual(cfg.repetitions, 5)
        self.assertEqual(cfg.profiles["small"].data_sizes_mb, (10, 20))
        self.assertEqual(cfg.profiles["small"].block_size_mb, 1)   # untouched keys survive
        other = parse_config(copy.deepcopy(r))                    # different board: no override
        self.assertEqual(other.repetitions, 10)


if __name__ == "__main__":
    unittest.main()
