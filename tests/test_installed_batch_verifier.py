"""Synthetic clock measurements for the installed-runtime verifier."""

from pathlib import Path
import runpy
import unittest

import support  # noqa: F401


timing_metrics = runpy.run_path(str(
    Path(__file__).resolve().parents[1] / "tools/verify_installed_batch_runtime.py"))["timing_metrics"]


class InstalledBatchVerifierTests(unittest.TestCase):
    def test_small_clock_drift_preserves_wall_clock_deadline(self):
        result = timing_metrics([(1000.0, 20.0), (1600.001, 619.987)], 1000.0005, 600)
        self.assertTrue(result["passed"])
        self.assertFalse(result["delivered_before_persisted_deadline"])
        self.assertLess(result["monotonic_elapsed_seconds"], 600)

    def test_early_delivery_fails_even_when_rounded_to_deadline(self):
        result = timing_metrics([(1000.0, 20.0), (1600.0000001, 620.0)], 1000.0000002, 600)
        self.assertFalse(result["passed"])
        self.assertTrue(result["delivered_before_persisted_deadline"])

    def test_large_clock_change_fails(self):
        result = timing_metrics([(1000.0, 20.0), (1600.1, 618.0)], 1000.001, 600)
        self.assertFalse(result["passed"])

    def test_late_delivery_fails(self):
        result = timing_metrics([(1000.0, 20.0), (1603.1, 623.1)], 1000.001, 600)
        self.assertFalse(result["passed"])


if __name__ == "__main__":
    unittest.main()
