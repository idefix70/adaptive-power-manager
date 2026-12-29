"""Pure historical diagnostics and Recorder API boundary; no real control."""
import json
from datetime import datetime, timezone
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
from adaptive_power_manager.grid_history import (ReplayOptions, export_value, replay, read_chunk,
    MAX_RECORDS, MAX_HOURS, MAX_HOLD_S)

CFG=ShadowConfig(sign="export_positive",zero_wait_s=2)
OPTS=ReplayOptions(hours=1,hold_s=10)
START=1000

def series(values,offset=0):
    return [(START+offset+i,x,"W") for i,x in enumerate(values)]

class GridHistoryTests(unittest.TestCase):
    def simulate(self,records,seconds,config=CFG,reserve=50.,options=OPTS):
        return replay(records,START,START+seconds,config,reserve,options)

    def test_options_default_and_window(self):
        o=ReplayOptions.from_options({})
        self.assertEqual((o.hours,o.offset_hours,o.hold_s),(24,0,10))
        self.assertEqual(o.window(100000.9),(13540,99940))
        self.assertEqual(ReplayOptions(1,24,10).window(100000),(9940,13540))
        for bad in ({"history_hours":0},{"history_hours":25},{"history_hours":1.1},
                    {"history_hours":True},{"history_hold_s":61},{"history_hold_s":0},
                    {"history_offset_hours":-1},{"history_offset_hours":8761}):
            with self.assertRaises(ValueError):
                ReplayOptions.from_options(bad)

    def test_units_signs_invalid_states_and_bounds(self):
        self.assertEqual(export_value("-2.5","kW","export_negative"),2500.)
        self.assertEqual(export_value("25","W","export_negative"),-25.)
        for raw,unit in [(1,None),(1,"kWh"),("unknown","W"),("unavailable","W"),
                         ("nan","W"),("inf","W"),(True,"W"),(1e300,"kW")]:
            self.assertIsNone(export_value(raw,unit,"export_positive"))
        self.assertIsNone(export_value("100","W","unconfigured"))

    def test_missing_and_invalid_intervals_not_zero_or_filled(self):
        records=[(1002,200,"W"),(1005,"unavailable","W"),(1014,0,"W"),(1029,50,"kWh")]
        r=self.simulate(records,40)
        s=r["summary"]
        self.assertEqual(r["status"],"limited")
        self.assertEqual(s["covered_seconds"],13)
        self.assertEqual(s["excluded_seconds"],27)
        self.assertEqual(s["invalid_state_seconds"],19)
        self.assertEqual(s["gap_or_unrecorded_seconds"],8)
        self.assertEqual(s["reference_positive_seconds"],3)
        self.assertEqual(s["reference_zero_seconds"],10)
        self.assertAlmostEqual(s["variants"]["fast"]["export_wh"],200*3/3600,places=4)
        self.assertEqual(s["variants"]["fast"]["rotations"],0)
        self.assertIsNone(r["trace"][5]["reference_export_w"])
        self.assertIsNone(r["trace"][24]["reference_export_w"])
        self.assertEqual(s["segments"],2)

    def test_empty_and_no_surplus_are_distinguished(self):
        r=self.simulate([],30)
        self.assertEqual(r["status"],"no_data")
        self.assertEqual(r["summary"]["covered_seconds"],0)
        self.assertEqual(r["summary"]["status_reason"],"no_usable_history")
        r=self.simulate(series([-100,0,30]*10),30)
        self.assertEqual(r["status"],"limited")
        self.assertEqual(r["summary"]["status_reason"],"no_usable_surplus")
        self.assertEqual(r["summary"]["covered_seconds"],30)
        self.assertEqual(r["summary"]["variants"]["fast"]["modeled_extra_import_wh"],0.)

    def test_matched_reference_and_reserve_comparisons(self):
        records=series([0]*20+[5500]*80+[1800]*35+[3000]*50+[300]*45+[-600]*70)
        r=self.simulate(records,len(records))
        s=r["summary"];v=s["variants"]
        self.assertEqual(r["status"],"completed")
        self.assertEqual(set(v),{"baseline","fast","baseline_delayed","fast_delayed",
                                 "fast_zero_reserve","fast_higher_reserve"})
        self.assertTrue(all(x["export_wh"]==v["fast"]["export_wh"] for x in v.values()))
        self.assertEqual(v["fast"]["usable_surplus_wh"],v["baseline_delayed"]["usable_surplus_wh"])
        self.assertEqual((v["fast_zero_reserve"]["reserve_w"],v["fast_higher_reserve"]["reserve_w"]),(0.,100.))
        self.assertGreater(v["fast_zero_reserve"]["usable_surplus_wh"],v["fast"]["usable_surplus_wh"])
        self.assertGreater(v["fast"]["usable_surplus_wh"],v["fast_higher_reserve"]["usable_surplus_wh"])
        self.assertGreater(v["baseline"]["modeled_extra_import_wh"],v["fast"]["modeled_extra_import_wh"])
        self.assertGreater(v["fast_delayed"]["modeled_extra_import_wh"],v["fast"]["modeled_extra_import_wh"])
        self.assertFalse(r["eligible_for_live_control"])
        self.assertFalse(r["eligible_for_live_curve"])
        for tick in r["trace"]:
            for name,state in tick["variants"].items():
                budget=max(0,(state["reported_export_w"] or 0)-v[name]["reserve_w"])
                self.assertLessEqual(state["target_w"],budget+.01)
        # 5500 W change cannot appear in delayed controller before t+4.
        self.assertEqual(r["trace"][20]["variants"]["fast"]["reported_export_w"],5500.)
        self.assertEqual(r["trace"][23]["variants"]["fast_delayed"]["reported_export_w"],0.)
        self.assertEqual(r["trace"][24]["variants"]["fast_delayed"]["reported_export_w"],5500.)
        json.dumps(r,allow_nan=False)

    def test_rotation_only_after_real_model_heat_and_regular_zero(self):
        tiny=[53.9]+[0]*9+[56.8]+[0]*9+[56.8]+[0]*9
        records=series(tiny+[1000]*60+[0]*80+[1000]*60+[0]*80)
        r=self.simulate(records,len(records))
        v=r["summary"]["variants"]["fast"]
        self.assertEqual(v["ignored_no_heat_cycles"],3)
        self.assertEqual(v["rotations"],2)
        self.assertEqual(v["next_lead"],3)
        self.assertEqual([x["next_lead"] for x in r["rotation_details"]["fast"]],[2,3])
        self.assertTrue(all(x["confirmed_peak_model_w"]>1 for x in r["rotation_details"]["fast"]))

    def test_missing_reference_interrupts_and_never_uses_pre_gap_delay(self):
        # The first heating cycle has no confirmed zero. No rotation across gap.
        records=series([1200]*45)+series([0]*60,offset=70)
        r=self.simulate(records,130)
        v=r["summary"]["variants"]["fast"]
        self.assertEqual(v["rotations"],0)
        self.assertEqual(v["interrupted_cycles"],1)
        self.assertEqual(r["summary"]["segments"],2)
        self.assertEqual(r["summary"]["covered_seconds"],114)
        self.assertIsNone(r["trace"][70]["variants"]["fast_delayed"]["reported_export_w"])
        self.assertEqual(r["trace"][74]["variants"]["fast_delayed"]["reported_export_w"],0.)

    def test_subsecond_invalid_event_interrupts_qualification(self):
        records=series([1200]*40+[0]*60)
        records.append((1039.5,"unavailable","W"))
        r=self.simulate(records,100)
        self.assertEqual(r["summary"]["variants"]["fast"]["rotations"],0)
        self.assertEqual(r["summary"]["record_discontinuities"],1)

    def test_no_artificial_start_state_or_future_state_chart(self):
        records=[(1000.7,1000,"W"),(1001.8,100,"W")]
        r=self.simulate(records,5)
        self.assertIsNone(r["trace"][0]["reference_export_w"])
        self.assertEqual(r["trace"][1]["reference_export_w"],1000.)
        self.assertEqual(r["trace"][2]["reference_export_w"],100.)
        self.assertEqual(r["summary"]["covered_seconds"],4)

    def test_trace_bounded_and_no_fictitious_records(self):
        r=self.simulate(series([0]*4000),4000)
        self.assertLessEqual(len(r["trace"]),360)
        self.assertEqual(r["summary"]["reference_zero_seconds"],4000)
        self.assertLess(len(json.dumps(r)),500_000)

    def test_recorder_api_uses_full_actual_states_no_synthetic_start(self):
        def state(t,raw,unit):
            return types.SimpleNamespace(last_updated=datetime.fromtimestamp(t,timezone.utc),
                state=raw,attributes={"unit_of_measurement":unit})
        class API:
            @staticmethod
            def get_significant_states(hass,start,end,**kw):
                self.assertEqual(start.timestamp(),999)
                self.assertEqual(end.timestamp(),1010)
                self.assertEqual(kw,{"entity_ids":["sensor.grid"],"include_start_time_state":False,
                    "significant_changes_only":False,"minimal_response":False,"no_attributes":False})
                return {"sensor.grid":[state(999.5,"1","kW"),state(1000,"2","kW"),
                                       state(1001,"unavailable",None),state(1010,"10","W")]}
        self.assertEqual(read_chunk(API,None,"sensor.grid",1000,1010),[(1000.,"2","kW"),(1001.,"unavailable",None)])

if __name__=="__main__":
    unittest.main()
