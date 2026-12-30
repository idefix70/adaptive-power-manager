"""Pure offline closed-loop tests. No HA or writable devices."""
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

PACKAGE="adaptive_power_manager"
if PACKAGE not in sys.modules:
    pkg=types.ModuleType(PACKAGE)
    pkg.__path__=[str(Path(__file__).resolve().parents[1]/"custom_components"/PACKAGE)]
    sys.modules[PACKAGE]=pkg

from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.closed_loop import (
    EVENT, STRATEGIES, INVARIANTS, Timing, Scenario, compare_closed_loop,
    scenarios, simulate, timings,
)
from adaptive_power_manager.grid_cadence import CadenceTracker

CFG=ShadowConfig(grid_entity="sensor.export",import_entity="sensor.import",sign="export_positive",zero_wait_s=5)
RESERVE=50.


class ClosedLoopTests(unittest.TestCase):
    def test_recent_window_follows_changed_cadence_and_skew(self):
        tr=CadenceTracker(("feed_in","import"),0.,"ha_events")
        for t in (1+6*i for i in range(100)):
            tr.report("feed_in",t,True,"reported",t)
            tr.report("import",t+.013,True,"changed",t+.013)
        for t in (601+2*i for i in range(65)):
            tr.report("feed_in",t,True,"reported",t)
            tr.report("import",t+.013,True,"changed",t+.013)
        d=tr.snapshot(t+.013)
        self.assertGreater(d["paired_progress"]["median_s"],3)
        self.assertEqual(d["recent_paired_progress"]["median_s"],2.)
        self.assertEqual(d["recent_component_skew_s"]["median_s"],.013)
        measured=timings(d,True)[-1]
        self.assertEqual(measured.name,"measured_recent")
        self.assertEqual(measured.intervals,(2.,)*5)
        self.assertEqual(measured.skew_s,.013)
        tr.report("import",t+2,False,"changed",t+2)
        d=tr.snapshot(t+2)
        self.assertEqual(d["recent_paired_progress"]["window_count"],0)
        self.assertEqual(len(timings(d,True)),4)

    def test_fictional_net_measurement_includes_heat_and_reconstruction(self):
        case=Scenario("steady",tuple([0.]*10+[1300.]*120+[0.]*50))
        timing=Timing("2s",(2.,))
        a=simulate(CFG,RESERVE,timing,case,"matched_feedback",True)
        b=simulate(CFG,RESERVE,timing,case,"net_only_comparison",True)
        self.assertTrue(a["invariant_ok"] and b["invariant_ok"])
        self.assertGreater(a["modeled_usable_capture_wh"],b["modeled_usable_capture_wh"])
        self.assertTrue(any(r["net_meter_w"]<500 and r["reference_without_heaters_w"]==1300 for r in a["trace"]))
        for r in a["trace"]:
            if r["valid"]:
                self.assertLessEqual(r["sample_stamp_s"],r["t_s"])
                self.assertAlmostEqual(r["estimated_budget_before_reserve_w"],r["received_net_w"]+r["received_heater_w"],places=2)
                self.assertLessEqual(sum(r["targets_w"]),max(0,r["estimated_budget_before_reserve_w"]-RESERVE)+.003)

    def test_faults_and_rotation_in_all_strategies_splits_and_single(self):
        for cfg in (CFG,ShadowConfig(grid_entity="sensor.net",sign="export_positive",zero_wait_s=5)):
            for case in scenarios(cfg,RESERVE):
                if case.name not in ("rotating_plateaus","import_or_net_dropout","heater_feedback_dropout"):
                    continue
                for strategy in STRATEGIES:
                    with self.subTest(case=case.name,strategy=strategy,split=bool(cfg.import_entity)):
                        r=simulate(cfg,RESERVE,Timing("2s",(2.,)),case,strategy,True)
                        self.assertTrue(r["invariant_ok"])
                        self.assertTrue(all(r[k]==0 for k in INVARIANTS))
                        if case.missing:
                            self.assertGreater(r["unavailable_input_seconds"],10.)
                            self.assertTrue(any(not row["valid"] and row["t_s"]>110 for row in r["trace"]))
                            for row in r["trace"]:
                                if not row["valid"] or row["reported_import"]:
                                    self.assertEqual(row["levels_pct"],[0.,0.,0.])
                        elif strategy!="net_only_comparison":
                            self.assertEqual([x["next_phase"] for x in r["rotations"]],[2,3,1,2])

    def test_report_contains_independent_timing_comparison_no_live_selection(self):
        case=Scenario("small",tuple([0.]*6+[1000.]*20+[0.]*20))
        progress=[]
        with patch("adaptive_power_manager.closed_loop.scenarios",return_value=(case,)):
            report=compare_closed_loop(CFG,RESERVE,{},lambda d,n:progress.append((d,n)))
        self.assertEqual(report["mode"],EVENT)
        self.assertEqual(report["status"],"limited")
        self.assertFalse(report["eligible_for_live_control"])
        self.assertFalse(report["eligible_for_live_curve"])
        self.assertEqual(set(report["summary"]["timing_comparison"]),{"1s","2s","3s","6s"})
        self.assertEqual(progress[-1],(24,24))
        self.assertTrue(report["summary"]["invariant_ok"])
        self.assertNotIn("selected_parameters",report["summary"])


if __name__=="__main__":
    unittest.main()
