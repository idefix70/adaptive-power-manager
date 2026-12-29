"""Split power sources, causal paired history, and synthetic-only search."""
import json
from datetime import datetime,timezone
from pathlib import Path
import sys
import types
import unittest

PACKAGE="adaptive_power_manager"
if PACKAGE not in sys.modules:
    pkg=types.ModuleType(PACKAGE)
    pkg.__path__=[str(Path(__file__).resolve().parents[1]/"custom_components"/PACKAGE)]
    sys.modules[PACKAGE]=pkg

from adaptive_power_manager.cascade import ShadowConfig
from adaptive_power_manager.grid_source import PairProgress, read_grid
from adaptive_power_manager.grid_history import (ReplayOptions, build_reference, replay, reference_metrics)
from adaptive_power_manager.grid_search import day_candidates, finish_search, overlay, WINDOW_S

CFG=ShadowConfig(grid_entity="sensor.export",sign="export_positive",import_entity="sensor.import",zero_wait_s=2)
OPTS=ReplayOptions(hours=1,hold_s=10,scan_days=1)
START=1000

def series(values,offset=0):
    return [(START+offset+i,v,"W") for i,v in enumerate(values)]

class GridSplitSearchTests(unittest.TestCase):
    def test_options_backward_compatibility_and_split_validation(self):
        old=ShadowConfig.from_options({"shadow_enabled":True,"grid_entity":"sensor.grid","grid_sign":"export_negative"})
        self.assertEqual(old.import_entity,"")
        good=ShadowConfig.from_options({"shadow_enabled":True,"grid_entity":"sensor.export","grid_sign":"export_positive",
                                        "grid_import_entity":"sensor.import"})
        self.assertEqual(good.import_entity,"sensor.import")
        for extra in ({"grid_import_entity":"sensor.export"},{"grid_sign":"export_negative"},
                      {"grid_sign":"unconfigured"},{"grid_entity":""},{"grid_import_entity":"number.import"},
                      {"grid_import_entity":"sensor."}):
            with self.assertRaises(ValueError):
                ShadowConfig.from_options(dict({"shadow_enabled":True,"grid_entity":"sensor.export",
                    "grid_sign":"export_positive","grid_import_entity":"sensor.import"},**extra))
        self.assertEqual(ReplayOptions.from_options({}).scan_days,7)
        for days in (0,11,True,1.5):
            with self.assertRaises(ValueError):
                ReplayOptions.from_options({"history_scan_days":days})

    def test_paired_progress_both_must_advance_and_regression(self):
        p=PairProgress()
        self.assertEqual(p.update((10,11)),10)
        self.assertEqual(p.update((12,11)),10)
        self.assertEqual(p.update((12,13)),12)
        self.assertEqual(p.update((12,14)),12)
        self.assertIsNone(p.update((11,15)))
        self.assertEqual(p.update((16,16)),16)

    def test_split_read_uses_nonnegative_magnitudes_and_both_fresh(self):
        def state(value,unit="W",ts=100):
            return types.SimpleNamespace(state=str(value),attributes={"unit_of_measurement":unit},
                last_reported=datetime.fromtimestamp(ts,timezone.utc))
        hass=types.SimpleNamespace(states={"sensor.export":state(.8,"kW"),"sensor.import":state(300,ts=99)})
        v,st,c,r=read_grid(hass,CFG,101,80)
        self.assertEqual((v,st,c["grid_feed_in_w"],c["grid_import_w"],r),(500.,(100,99),800.,300.,None))
        hass.states["sensor.export"]=state(0)
        self.assertEqual(read_grid(hass,CFG,101,80)[0],-300.)
        for invalid in (state(10,ts=90),state("unavailable"),state(-1),state(1,"kWh")):
            hass.states["sensor.import"]=invalid
            value,_,context,reason=read_grid(hass,CFG,101,80)
            self.assertIsNone(value)
            self.assertIsNone(context["grid_import_w"])
            self.assertEqual(reason,"grid_import_report_invalid_or_stale")
        del hass.states["sensor.import"]
        self.assertIsNone(read_grid(hass,CFG,101,80)[0])

    def test_history_does_not_extend_other_channels_age(self):
        exp=[(START,1000,"W")]
        imp=series([300]*30)
        ref=build_reference(exp,START,START+30,CFG,OPTS,imp)
        m=reference_metrics(ref,50)
        self.assertEqual(m["covered_seconds"],10)
        self.assertEqual(m["export_or_signed_covered_seconds"],10)
        self.assertEqual(m["import_covered_seconds"],30)
        self.assertEqual(ref.frames[9].net,700.)
        self.assertEqual(ref.frames[9].progress_stamp,START)
        self.assertIsNone(ref.frames[10].net)
        self.assertIsNone(ref.frames[29].net)
        self.assertEqual(build_reference(imp,START,START+30,CFG,OPTS,[]).frames[0].net,None)

    def test_history_signed_net_and_paired_progress(self):
        exp=series([500,0,500,0,1000,1000,1000])
        imp=[(START,200,"W"),(START+2,300,"W"),(START+6,200,"W")]
        r=build_reference(exp,START,START+7,CFG,OPTS,imp)
        self.assertEqual([f.net for f in r.frames],[300,-200,200,-300,700,700,800])
        self.assertEqual([f.progress_stamp for f in r.frames],
                         [START,START,START+2,START+2,START+2,START+2,START+6])
        out=replay(exp,START,START+7,CFG,50,OPTS,1,imp)
        self.assertEqual(out["summary"]["reference_negative_seconds"],2)
        self.assertAlmostEqual(out["summary"]["reference_net_import_wh"],500/3600,places=4)
        self.assertEqual(out["summary"]["grid_source_mode"],"split_export_import")
        self.assertFalse(out["eligible_for_live_control"])
        json.dumps(out,allow_nan=False)

    def test_negative_or_invalid_direction_breaks_history(self):
        exp=series([500,-100,500,500])
        imp=series([100,100,"unavailable",100])
        ref=build_reference(exp,START,START+4,CFG,OPTS,imp)
        self.assertEqual([f.net for f in ref.frames],[400,None,None,400])
        self.assertEqual(ref.frames[3].segment,2)
        self.assertEqual(ref.metadata["invalid_records"],2)

    def test_delayed_history_uses_oldest_channel_age(self):
        exp=[(START,1000,"W"),(START+10,1000,"W")]
        imp=series([100]*20)
        d=replay(exp,START,START+20,CFG,50,OPTS,1,imp)
        # At second 10, delayed paired value still depends on the record from t=0,
        # so it cannot be used even though import reports continued.
        self.assertIsNone(d["trace"][10]["variants"]["fast_delayed"]["reported_export_w"])
        self.assertEqual(d["trace"][14]["variants"]["fast_delayed"]["reported_export_w"],900.)

    def test_search_ranks_real_energy_not_uncovered_peaks_and_keeps_synthetic_separate(self):
        exp=series([200]*90)+series([5000]*180,WINDOW_S)
        imp=series([100]*90)+series([0]*180,WINDOW_S)
        ms,real,synth=day_candidates(exp,imp,START,START+2*WINDOW_S,CFG,OPTS,50.)
        self.assertEqual(real[1].start,START+WINDOW_S)
        self.assertEqual(synth[3],"paired_net")
        r=finish_search(ms,real,synth,CFG,OPTS,50.,START,START+2*WINDOW_S)
        self.assertEqual(r["status"],"limited")
        self.assertEqual(r["summary"]["windows_scanned"],2)
        self.assertEqual(r["historical_replay"]["mode"],"historical_grid_replay")
        self.assertEqual(r["synthetic_replays"]["smooth"]["mode"],"synthetic_history_overlay")
        self.assertEqual(r["synthetic_replays"]["smooth"]["summary"]["covered_seconds"],
                         r["summary"]["synthetic_selected_window"]["covered_seconds"])
        self.assertFalse(r["synthetic_replays"]["smooth"]["eligible_for_live_control"])
        self.assertFalse(r["eligible_for_live_curve"])
        json.dumps(r,allow_nan=False)

    def test_synthetic_fallback_does_not_claim_missing_import_is_zero(self):
        exp=series([0]*10)
        imp=series([300]*180,WINDOW_S)
        ms,real,synth=day_candidates(exp,imp,START,START+2*WINDOW_S,CFG,OPTS,50.)
        self.assertIsNone(real)
        self.assertEqual(synth[3],"import_pattern_only")
        r=finish_search(ms,real,synth,CFG,OPTS,50.,START,START+2*WINDOW_S)
        self.assertIsNone(r["historical_replay"])
        self.assertEqual(r["summary"]["synthetic_basis"],"import_pattern_only")
        self.assertEqual(r["status"],"limited")
        self.assertEqual(r["synthetic_replays"]["smooth"]["summary"]["source"],"synthetic_overlay_on_recorder_reference")
        self.assertTrue(all(m["covered_seconds"]==0 for m in ms))
        self.assertEqual(r["synthetic_replays"]["cloud_steps"]["summary"]["covered_seconds"],189)

    def test_overlay_does_not_fill_gaps_or_invent_fresh_reports(self):
        ref=build_reference(series([0]*10),START,START+60,CFG,OPTS,series([100]*10))
        for profile in ("smooth","cloud_steps"):
            synthetic=overlay(ref,profile,CFG.caps,"paired_net")
            for orig,changed in zip(ref.frames,synthetic.frames):
                self.assertEqual(orig.age_stamp,changed.age_stamp)
                self.assertEqual(orig.progress_stamp,changed.progress_stamp)
                self.assertEqual(orig.segment,changed.segment)
                if orig.net is None:
                    self.assertIsNone(changed.net)
                else:
                    self.assertAlmostEqual(changed.net,orig.net+changed.fictional_pv_w)
            self.assertEqual(sum(f.net is not None for f in synthetic.frames),19)

if __name__=="__main__":
    unittest.main()
