"""End-to-end regression checks. Run via CTest or pass a built binary."""

import csv
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from baseline.__main__ import simulate
from tools.make_example import encode, generate
from tools.inspect_qir import inspect

BINARY = ROOT / "build/concorde_team"
DUAL = ROOT / "configs/dual_smt.cfg"
CASES = [
    ("mean2", DUAL, "dual", 2127, 2100),
    ("mean4", DUAL, "smt", 1628, 1238),
    ("mean4", ROOT / "configs/quad.cfg", "quad", 1384, 1255),
]


def run(package, config=DUAL, *args, check=True):
    return subprocess.run(
        [BINARY, package, config, *args],
        capture_output=True,
        text=True,
        check=check,
        timeout=10,
    )


def profile(package, config=DUAL):
    out = run(package, config, "--cache-stats")
    workers = list(csv.DictReader(out.stdout.splitlines()))
    counts = {
        row.pop("path"): {k: int(v) for k, v in row.items()}
        for row in csv.DictReader(out.stderr.splitlines())
    }
    return workers, counts


def cycles(rows):
    return max(int(r["last"]) for r in rows) - min(int(r["first"]) for r in rows)


class SimulatorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)

    def config(self, **updates):
        path = self.path / "hardware.cfg"
        values = dict(line.split() for line in DUAL.read_text().splitlines())
        values.update(updates)
        path.write_text("".join(f"{k} {v}\n" for k, v in values.items()))
        return path

    def test_archived_workers(self):
        for name, cfg, golden, expected, _ in CASES:
            with self.subTest(case=golden):
                pkg = ROOT / "examples" / name
                out = run(pkg, cfg)
                self.assertEqual(out.stderr, "")
                self.assertEqual(
                    out.stdout, (ROOT / f"tests/golden/{golden}.csv").read_text()
                )
                rows, stats = profile(pkg, cfg)
                self.assertEqual(rows, list(csv.DictReader(out.stdout.splitlines())))
                for row in rows:
                    trace = inspect(pkg / f"context_{row['ctx']}.ir", limit=0)
                    for key in ("macros", "uops", "physical_hash"):
                        self.assertEqual(int(row[key]), trace[key])
                self.assertEqual(cycles(rows), expected)
                self.assertEqual(set(stats), {"ifetch", "load", "store"})
                for v in stats.values():
                    self.assertEqual(
                        v["l2_probes"], v["l1_tag_misses"] + v["permission_misses"]
                    )
                    self.assertLessEqual(
                        v["l2_misses"] + v["merged_reads"], v["l2_probes"]
                    )
                for field, total in (
                    ("l2_misses", "dram_misses"),
                    ("probes", "memory_requests"),
                    ("remote", "remote"),
                    ("merged_reads", "merged_reads"),
                ):
                    self.assertEqual(
                        sum(v[field] for v in stats.values()), int(rows[0][total])
                    )

    def test_python_baseline(self):
        for name, cfg, _, _, expected in CASES:
            with self.subTest(name=name, config=cfg.name):
                result = simulate(ROOT / "examples" / name, cfg)
                self.assertEqual(result["cycles"], expected)
                self.assertEqual(result["core_clock_ticks_iterated"], 0)

    def test_service_replay(self):
        pkg = ROOT / "examples/mean4"
        key = simulate(pkg, DUAL)["triggers"][0]
        result = simulate(pkg, DUAL, [{"key": key, "service": 19}])
        self.assertEqual(result["applied_services"], 1)
        with self.assertRaises(ValueError):
            simulate(pkg, DUAL, [{"key": [0, 0, 0, 9999], "service": 19}])

    def test_coalescing(self):
        for pattern, misses, merged, duration in (
            ("shared", 1, 1, 100),
            ("private", 2, 0, 127),
        ):
            pkg = self.path / pattern
            generate(pkg, pattern)
            rows, paths = profile(pkg)
            self.assertEqual(paths["load"]["l1_tag_misses"], 2)
            self.assertEqual(paths["load"]["l2_misses"], misses)
            self.assertEqual(paths["load"]["merged_reads"], merged)
            self.assertEqual(cycles(rows), duration)

    def test_false_sharing(self):
        pkg = self.path / "writers"
        generate(pkg, "false-sharing")
        rows, paths = profile(pkg)
        self.assertEqual(int(rows[0]["invalidations"]), 2)
        self.assertEqual(paths["store"]["upgrades"], 1)
        self.assertEqual(paths["store"]["permission_misses"], 1)
        self.assertEqual(paths["store"]["remote"], 1)

    def test_split_line_and_writeback(self):
        pkg = self.path / "split"
        generate(pkg, "private")
        (pkg / "contexts.txt").write_text("0\n")
        ops = [(4096, 8, 1, 1, 0, 8192 + 60, 8, 6, [])]
        (pkg / "context_0.ir").write_bytes(encode(ops))
        rows, stats = profile(pkg, self.config(l2_bytes=64, l2_ways=1))
        self.assertEqual(cycles(rows), 0)
        self.assertEqual(stats["store"]["probes"], 2)
        self.assertEqual(stats["store"]["l2_evictions"], 2)
        self.assertEqual(stats["store"]["dirty_writebacks"], 1)

    def test_invalid_hardware(self):
        for params in (
            {"cores": 65},
            {"issueWidth": 0},
            {"period": 0},
            {"l1_ways": 7},
            {"numIQEntries": 1},
            {"commitWidth": 0},
            {"cacheLoadPorts": 0},
        ):
            with self.subTest(**params):
                out = run(ROOT / "examples/mean2", self.config(**params), check=False)
                self.assertEqual(out.returncode, 1)
                self.assertTrue(out.stderr.strip())

    def test_bad_package(self):
        pkg = self.path / "bad"
        generate(pkg, "shared")
        (pkg / "contexts.txt").write_text("0 0")
        self.assertIn("context", run(pkg, check=False).stderr)
        (pkg / "contexts.txt").write_text("0")
        path = pkg / "context_0.ir"
        data = bytearray(path.read_bytes())
        path.write_bytes(data[:-1])
        self.assertIn("invalid QIR1", run(pkg, check=False).stderr)
        struct.pack_into("<i", data, 12 + 4 * 40, 3)
        path.write_bytes(data)
        self.assertIn("noncausal", run(pkg, check=False).stderr)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        BINARY = Path(sys.argv.pop(1)).resolve()
    unittest.main(verbosity=2)
