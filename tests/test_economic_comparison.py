"""Tests for causal new variants, energy/cost accounting and offline ranking."""
import json
import math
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
from adaptive_power_manager.closed_loop import simulate, Timing, Scenario, INVARIANTS
from adaptive_power_manager.response_policy import CAPTURE_STRATEGIES, FeedbackPolicy, RESPONSE_MODELS, shortened_age_limit
from adaptive_power_manager.economic_comparison import Tariffs, CANDIDATES, compare_economics, economic_cases, ledger, _comparison, EVENT

CFG=ShadowConfig(grid_entity="sensor.export",import_entity="sensor.import",sign="export_positive",zero_wait_s=5)
TIMING=Timing("2s",(2.,))


class EconomicsTests(unittest.TestCase):
    def test_tariffs_defaults_custom_and_bad_inputs(self):
        self.assertEqual(Tariffs.from_options({}),Tariffs(.33,.082))
        self.assertEqual(Tariffs.from_options({"economic_import_eur_kwh":.4,"economic_export_eur_kwh":0}),Tariffs(.4,0))
        for value in (float("nan"),float("inf"),-1,11,True,"0.33",None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Tariffs(value,.082)

    def test_energy_cost_accounting_not_profit(self):
        r=simulate(CFG,50,TIMING,Scenario("surplus",tuple([0.]*5+[1000.]*55+[-500.]*40)),
                   "capture_fast",response="legacy")
        v=ledger([r],Tariffs())
        self.assertAlmostEqual(v["modeled_heat_wh"],v["modeled_capture_wh"]+v["modeled_extra_import_wh"],places=3)
        self.assertAlmostEqual(v["modeled_capture_wh"],v["modeled_usable_capture_wh"]+v["modeled_reserve_consumption_wh"],places=3)
        self.assertAlmostEqual(v["remaining_export_wh"],v["export_wh"]-v["modeled_capture_wh"],places=4)
        self.assertGreater(v["reference_net_import_wh"],0)
        self.assertAlmostEqual(v["incremental_import_cost_eur"],.33*v["modeled_extra_import_wh"]/1000,places=7)
        self.assertAlmostEqual(v["forgone_feed_in_eur"],.082*v["modeled_capture_wh"]/1000,places=7)
        self.assertAlmostEqual(v["heat_opportunity_cost_eur"],v["incremental_import_cost_eur"]+v["forgone_feed_in_eur"],places=7)
        self.assertAlmostEqual(v["tariff_weighted_capture_index"],(.082*v["modeled_usable_capture_wh"]-.33*v["modeled_extra_import_wh"])/1000,places=7)
        self.assertGreater(v["heat_opportunity_cost_eur_kwh"],0)
        self.assertLessEqual(v["persistent_extra_import_wh"],v["modeled_extra_import_wh"])

    def test_zero_export_and_zero_heat_are_finite(self):
        r=simulate(CFG,50,TIMING,Scenario("zero",tuple([-100.]*20)),"capture_fast")
        v=ledger([r],Tariffs(.33,0))
        self.assertEqual(v["modeled_extra_import_wh"],0)
        self.assertEqual(v["tariff_weighted_capture_index"],0)
        self.assertIsNone(v["heat_opportunity_cost_eur_kwh"])
        self.assertEqual(v["remaining_export_wh"],0)

    def test_confirmed_stable_reports_and_gaps_are_causal(self):
        p=FeedbackPolicy("capture_stable")
        z=[0.,0.,0.]
        for stamp in (0.,2.,4.):
            p.budget(stamp,stamp,3000,z,z,z,2950,0,2,CFG.caps,50)
        self.assertEqual(p.stable_fast_reports,0)
        p.budget(5,4,3000,z,z,z,2950,0,2,CFG.caps,50)
        self.assertEqual(p.stable_fast_reports,0)
        b,up=p.budget(6,6,3000,z,z,z,2950,0,2,CFG.caps,50)
        self.assertTrue(up)
        self.assertAlmostEqual(b,1250)
        self.assertEqual(p.stable_fast_reports,1)
        p.budget(8,8,1900,z,z,z,1850,0,2,CFG.caps,50)
        self.assertEqual(p.stable_differences,0)
        p.reset()
        self.assertIsNone(p.stable_since)
        self.assertEqual(shortened_age_limit("capture_fast",2.,10.),4.5)
        self.assertEqual(shortened_age_limit("capture_fast",6.,10.),10.)
        self.assertEqual(shortened_age_limit("confirmed_steps",2.,10.),10.)

    def test_constant_surplus_and_communication_faults(self):
        for case in economic_cases(CFG,50):
            if case.name not in ("constant_surplus","import_or_net_dropout","heater_feedback_dropout"):
                continue
            for strategy in CAPTURE_STRATEGIES:
                for model in RESPONSE_MODELS:
                    with self.subTest(case=case.name,strategy=strategy,model=model):
                        r=simulate(CFG,50,TIMING,case,strategy,response=model,trace=True)
                        self.assertTrue(r["invariant_ok"])
                        self.assertTrue(all(r[k]==0 for k in INVARIANTS))
                        self.assertEqual(r["rise_without_new_feedback_ticks"],0)
                        if case.missing:
                            for point in r["trace"]:
                                if not point["valid"] or point["reported_import"]:
                                    self.assertEqual(point["levels_pct"],[0.,0.,0.])
                        else:
                            self.assertEqual(r["modeled_extra_import_wh"],0.)
                            self.assertEqual(r["steady_positive_reserve_consumption_wh"],0.)

    def test_ranking_penalizes_import_and_excludes_invariant_failure(self):
        case=Scenario("small",tuple([0.]*3+[1000.]*25+[0.]*10))
        base=ledger([simulate(CFG,50,TIMING,case,"matched_feedback")],Tariffs())
        bad=base|{"tariff_weighted_capture_index":100.,"invariant_ok":False}
        better=base|{"tariff_weighted_capture_index":base["tariff_weighted_capture_index"]+.01}
        rank,comp=_comparison({"matched_feedback":base,"better":better,"bad":bad})
        self.assertEqual(rank,["better","matched_feedback"])
        self.assertIsNone(comp["bad"]["rank"])

    def test_report_contains_all_candidates_models_tariffs_and_progress(self):
        case=Scenario("small",tuple([0.]*4+[1000.]*25+[0.]*20))
        progress=[]
        with patch("adaptive_power_manager.economic_comparison.economic_cases",return_value=(case,)):
            report=compare_economics(CFG,50,{},Tariffs(),lambda d,n:progress.append((d,n)))
        self.assertEqual(report["mode"],EVENT)
        self.assertEqual(report["status"],"limited")
        self.assertTrue(report["summary"]["invariant_ok"])
        self.assertFalse(report["eligible_for_live_control"] or report["eligible_for_live_curve"])
        s=report["summary"]
        self.assertEqual(s["tariffs_eur_kwh"],{"import":.33,"export":.082})
        self.assertEqual(s["reserve_w"],50)
        self.assertEqual(set(s["comparison"]),set(CANDIDATES))
        self.assertEqual(set(s["response_model_comparison"]),set(RESPONSE_MODELS))
        self.assertEqual(progress[-1],(108,108))
        self.assertLess(len(json.dumps(s,ensure_ascii=True)),14000)
        self.assertNotIn("selected_parameters",s)


if __name__=="__main__":
    unittest.main()
