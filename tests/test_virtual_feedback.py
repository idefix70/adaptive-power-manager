"""Tests for strictly synthetic, deterministic feedback and fault models."""
import json
from pathlib import Path
import sys
import types
import unittest

PACKAGE = "adaptive_power_manager"
if PACKAGE not in sys.modules:
    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / PACKAGE)]
    sys.modules[PACKAGE] = pkg

from adaptive_power_manager.virtual_feedback import (
    VirtualRegulator, nominal_level, nominal_power, virtual_feedback_test,
    SCENARIOS, FAULTS, FAULT_AT, RECOVER_AT, VIRTUAL_WATCHDOG_S,
    RATE_PP_S, simulate,
)


class VirtualFeedbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = virtual_feedback_test()

    def test_inverse_distinct_curves_and_endpoints(self):
        for p in (1, 2, 3):
            self.assertEqual(nominal_level(p, 0), 0)
            self.assertEqual(nominal_level(p, 10000), 100)
            self.assertEqual(nominal_power(p, 5), 0)
            self.assertAlmostEqual(nominal_power(p, nominal_level(p, 700)), 700, places=3)
        self.assertNotEqual(nominal_level(1, 700), nominal_level(3, 700))

    def test_limits_reset_and_anti_windup(self):
        reg = VirtualRegulator(1)
        for _ in range(120):
            old = reg.level
            self.assertTrue(0 <= reg.step(10000, 0) <= 100)
            self.assertLessEqual(abs(old-reg.level), RATE_PP_S)
        self.assertEqual(reg.level, 100)
        # Repeated high error cannot accumulate a hidden integral.
        self.assertLess(reg.step(10000, 12000), 100)
        self.assertEqual(reg.step(0, 1000), 0)
        self.assertLessEqual(reg.step(800, 0), RATE_PP_S)

    def test_invalid_or_latched_requests_zero(self):
        for value in (None, float("nan"), float("inf"), -1):
            reg = VirtualRegulator(2)
            reg.step(1000, 0)
            self.assertEqual(reg.step(1000, value), 0)
        reg = VirtualRegulator(3)
        reg.step(1000, 0)
        self.assertEqual(reg.step(1000, 0, locked=True), 0)

    def test_report_independent_and_json_safe(self):
        self.assertEqual(self.report["mode"], "synthetic_only")
        self.assertFalse(self.report["eligible_for_live_curve"])
        self.assertFalse(self.report["eligible_for_live_control"])
        self.assertEqual(self.report["status"], "completed")
        self.assertEqual(set(self.report["scenarios"]), set(SCENARIOS))
        json.dumps(self.report, allow_nan=False)
        self.assertEqual(self.report, virtual_feedback_test())

    def test_feedback_improves_disturbance_tracking_on_all_phases(self):
        for scenario in ("drift", "voltage_and_drift"):
            for p, metrics in self.report["summary"]["scenarios"][scenario]["phases"].items():
                with self.subTest(scenario=scenario, phase=p):
                    self.assertLess(metrics["feedback_steady_mae_w"], metrics["open_loop_steady_mae_w"] / 2)
                    self.assertLess(metrics["feedback_feasible_mae_w"], metrics["open_loop_feasible_mae_w"] / 2)

    def test_unreachable_not_mistaken_for_tracking_success(self):
        for p, metrics in self.report["summary"]["scenarios"]["unreachable"]["phases"].items():
            self.assertGreater(metrics["saturated_seconds"], 0)
            self.assertGreater(metrics["unreachable_seconds"], 0)
            self.assertGreater(metrics["feedback_steady_mae_w"], 100)
            self.assertLess(metrics["feedback_feasible_mae_w"], 10)

    def test_all_phases_independent_and_final_zero(self):
        for scenario in ("nominal", "drift", "voltage_and_drift", "unreachable"):
            v = self.report["scenarios"][scenario]["feedback"]["trace"]
            self.assertEqual(set(v), {"1", "2", "3"})
            self.assertNotEqual(v["1"][10]["target_w"], v["2"][10]["target_w"])
            for rows in v.values():
                self.assertTrue(all(0 <= r["request_pct"] <= 100 for r in rows))
                self.assertEqual(rows[-1]["request_pct"], 0)
                self.assertLessEqual(rows[-1]["plant_w"], 1)

    def test_fault_results_required_for_each_scenario(self):
        for scenario in FAULTS:
            with self.subTest(scenario=scenario):
                result = self.report["scenarios"][scenario]["feedback"]
                fault = result["fault"]
                self.assertTrue(fault["passed"])
                self.assertEqual(fault["detected_s"], FAULT_AT)
                self.assertTrue(fault["all_zero_requests_after_fault"])
                self.assertTrue(fault["no_auto_restart"])
                for rows in result["trace"].values():
                    self.assertTrue(all(r["request_pct"] == 0 and r["latched"]
                                        for r in rows if r["t_s"] >= FAULT_AT))
        lost = self.report["scenarios"]["communication_persistent"]["feedback"]
        self.assertEqual(lost["fault"]["shutdown"], "unconfirmed")
        self.assertIsNone(lost["fault"]["zero_confirmed_s"])
        self.assertTrue(lost["fault"]["hidden_plant_off_at_end"])
        recovered = self.report["scenarios"]["communication_recovered"]["feedback"]
        self.assertEqual(recovered["fault"]["virtual_watchdog_s"], FAULT_AT+VIRTUAL_WATCHDOG_S)
        self.assertGreaterEqual(recovered["fault"]["zero_confirmed_s"], RECOVER_AT+2)
        r = {x["t_s"]: x for x in recovered["trace"]["1"]}
        self.assertGreater(r[FAULT_AT]["applied_pct"], 0)
        self.assertIsNone(r[FAULT_AT]["feedback_w"])
        self.assertEqual(r[FAULT_AT+VIRTUAL_WATCHDOG_S]["applied_pct"], 0)

    def test_stale_report_rejected_despite_numeric_value(self):
        trace = self.report["scenarios"]["stale_feedback"]["feedback"]["trace"]["2"]
        r = {x["t_s"]: x for x in trace}
        self.assertIsNotNone(r[FAULT_AT]["reported_w"])
        self.assertEqual(r[FAULT_AT]["report_t_s"], FAULT_AT-1)
        self.assertIsNone(r[FAULT_AT]["feedback_w"])
        self.assertEqual(r[FAULT_AT]["request_pct"], 0)
        self.assertIsNotNone(r[RECOVER_AT]["feedback_w"])
        self.assertEqual(r[RECOVER_AT]["request_pct"], 0)

    def test_unknown_scenario_rejected(self):
        with self.assertRaises(ValueError):
            simulate("real")
