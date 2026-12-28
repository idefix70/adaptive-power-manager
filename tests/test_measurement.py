"""Adaptive measurement tests use only synthetic vectors and test adapters."""
import unittest
from test_apm import CalibrationPlanner, Target, VirtualCalibrationRunner
from adaptive_power_manager.calibration import synthetic_phase_sample
from adaptive_power_manager.calibration_core import stable
from adaptive_power_manager.measurement import MeasurementTiming, early_assessment, Acquisition


def vector(i, power=0, current=0, level=5, phase=1):
    r=synthetic_phase_sample(phase,level,100+i,230)
    r.update(wp=power,ap=current)
    return r


def measure(timing,target,rows=None,boundary=False):
    if rows is None:
        rows=[vector(i,level=target.percentage,phase=target.phase) for i in range(61)]
    plan=timing.begin(target,boundary)
    for i in range(1,len(rows)+1):
        chosen=rows[:i]
        if plan.consider(chosen):
            break
    meta=plan.finish(chosen)
    timing.record(target,meta)
    return meta, chosen


class MeasurementTests(unittest.TestCase):
    def test_reference_schedule_phase_independence_and_onset(self):
        timing=MeasurementTiming(10)
        m,r=measure(timing,Target(1,0,"coarse"))
        self.assertEqual((m["reason"],m["reference_result"],len(r)),("first_phase_point","passed",61))
        for level in (5,10,15,20):
            m,r=measure(timing,Target(1,level,"coarse"))
            self.assertEqual((m["decision"],m["duration_s"],len(r)),("short",15,16))
        m,_=measure(timing,Target(1,25,"coarse"))
        self.assertEqual(m["reason"],"periodic_reference")
        m,_=measure(timing,Target(1,30,"coarse"),[vector(i,current=.1,level=30) for i in range(61)])
        self.assertEqual(m["reason"],"first_measured_current")
        m,_=measure(timing,Target(1,35,"coarse"),[vector(i,power=20,current=.1,level=35) for i in range(61)])
        self.assertEqual(m["reason"],"first_measured_power")
        m,_=measure(timing,Target(1,40,"coarse"),boundary=True)
        self.assertEqual(m["reason"],"stage_boundary")
        m,_=measure(timing,Target(1,2.5,"check"))
        self.assertEqual(m["reason"],"stage_change")
        m,_=measure(timing,Target(2,0,"coarse"))
        self.assertEqual(m["reason"],"first_phase_point")
        self.assertEqual(timing.details()["short_points"],4)

    def test_early_requires_fresh_dense_vectors_stable_power_current_feedback(self):
        good=[vector(i,100,.5) for i in range(16)]
        self.assertTrue(early_assessment(good,10)["eligible"])
        variants=[
            good[:15],
            good[::2],
            good[:8]+good[11:]+[vector(16,100,.5),vector(17,100,.5)],
            [vector(i,100+(i%2)*6,.5) for i in range(16)],
            [vector(i,100+i*.3,.5) for i in range(16)],
            [vector(i,100,.5+i*.006) for i in range(16)],
        ]
        for rows in variants:
            self.assertFalse(early_assessment(rows,10)["eligible"])
        good[-1]["reports"]["wp"]=good[-2]["reports"]["wp"]
        self.assertFalse(early_assessment(good,10)["eligible"])
        good[-1]["reports"]["wp"]=good[-1]["t"]
        good[-1]["ilp"]+=.03
        self.assertFalse(early_assessment(good,10)["eligible"])

    def test_unstable_early_prefix_falls_back_to_full(self):
        timing=MeasurementTiming(10)
        measure(timing,Target(1,0,"coarse"))
        rows=[vector(i,100+6*(i%2),.5,level=5) for i in range(61)]
        # First measured current and power are independently full references;
        # use already-observed telemetry to exercise non-reference fallback.
        timing.phases[1]["power_seen"]=timing.phases[1]["current_seen"]=True
        self.assertTrue(stable(rows,60,7,20))
        meta,_=measure(timing,Target(1,5,"coarse"),rows)
        self.assertEqual((meta["decision"],meta["reference_result"]),("full","not_eligible"))
        self.assertEqual(timing.begin(Target(1,10,"coarse")).reason,"validation_required")

    def test_failed_reference_preserves_original_candidate_and_limits_publication(self):
        timing=MeasurementTiming(10)
        measure(timing,Target(1,0,"coarse"),[vector(i,100,.5,level=0) for i in range(61)])
        short,_=measure(timing,Target(1,5,"coarse"),[vector(i,100,.5) for i in range(61)])
        self.assertEqual(short["decision"],"short")
        rows=[vector(i,100 if i<16 else 104,.5,level=10) for i in range(61)]
        self.assertTrue(stable(rows,60,7,20))
        m,_=measure(timing,Target(1,10,"coarse"),rows,boundary=True)
        self.assertEqual(m["reference_result"],"failed")
        self.assertEqual(m["reference_error_w"],4)
        self.assertEqual(m["early_candidate"]["count"],16)
        self.assertEqual(timing.begin(Target(1,15,"coarse")).reason,"phase_backoff")
        self.assertEqual(timing.begin(Target(2,0,"coarse")).reason,"first_phase_point")
        base={"status":"checked","phases":{str(i):{"status":"checked"} for i in (1,2,3)}}
        quality=timing.combined_quality(base)
        self.assertEqual(quality["status"],"limited")
        self.assertEqual(quality["phases"]["1"]["status"],"limited")
        self.assertEqual(quality["measurement_timing"]["suspect_short_points"],1)

    def test_failed_first_reference_only_forces_full(self):
        timing=MeasurementTiming(10)
        m,_=measure(timing,Target(1,0,"coarse"),[vector(i,100 if i<16 else 104,.5,level=0) for i in range(61)])
        self.assertEqual(m["reference_result"],"failed")
        self.assertEqual(timing.details()["suspect_short_points"],0)
        self.assertEqual(timing.begin(Target(1,5,"coarse")).reason,"phase_backoff")

    def test_fixed_mode_no_shortening(self):
        timing=MeasurementTiming(10,False)
        for level in (0,5,10):
            m,_=measure(timing,Target(1,level,"coarse"))
            self.assertEqual((m["reason"],m["decision"],m["reference_result"]),("fixed_mode","full","not_applicable"))
        self.assertEqual(timing.details()["short_points"],0)

    def test_planner_revalidates_early_window(self):
        planner=CalibrationPlanner(error_w=10)
        t=planner.next_target()
        rows=[vector(i,level=0) for i in range(16)]
        meta=dict(decision="short",count=16,duration_s=15)
        with self.assertRaises(ValueError):
            planner.accept(t,rows,85,dict(meta,count=15))
        with self.assertRaises(ValueError):
            planner.accept(t,rows,85)
        rows[-1]["wp"]=6
        with self.assertRaises(ValueError):
            planner.accept(t,rows,85,meta)
        rows[-1]["wp"]=0
        self.assertEqual(planner.accept(t,rows,85,meta)["measurement_window"],meta)

    def test_extended_window_keeps_initial_candidate_for_reference_check(self):
        t=MeasurementTiming(10)
        measure(t,Target(1,0,"coarse"),[vector(i,100,.5,level=0) for i in range(61)])
        measure(t,Target(1,5,"coarse"),[vector(i,100,.5) for i in range(61)])
        target=Target(1,10,"coarse")
        acq=Acquisition(t.begin(target,boundary=True))
        for i in range(180):
            # Early calm, then a different plateau. Keep the early reference
            # even if it is later excluded during dynamic stabilization.
            power=100 if i<16 else max(70,100-(i-16)*.8)
            if acq.add(vector(i,power,.5,level=10),i):
                break
        m=acq.metadata()
        self.assertEqual(m["selection"],"extended_full_window")
        self.assertEqual(m["early_candidate"]["normalized_median_w"],100)
        self.assertEqual(m["reference_result"],"failed")
        t.record(target,m)
        self.assertEqual(t.details()["suspect_short_points"],1)
        self.assertGreater(t.details()["measurement_seconds"],t.details()["accepted_window_seconds"])

    def test_virtual_full_flow_reference_boundaries(self):
        planner=CalibrationPlanner(error_w=10)
        runner=VirtualCalibrationRunner(95,2,"normal")
        timing=MeasurementTiming(10)
        runner.timing=timing
        while (t:=planner.next_target()) is not None:
            rows,command,safety=runner.measure(t,lambda:False,planner.reference_boundary(t))
            meta=safety["measurement_window"]
            planner.accept(t,rows,command,meta)
            timing.record(t,meta)
        q=timing.combined_quality(planner.quality())
        self.assertEqual(q["status"],"checked")
        d=q["measurement_timing"]
        self.assertEqual(d["short_points"]+d["full_points"],123)
        self.assertGreater(d["short_points"],0)
        self.assertGreater(d["full_points"],0)
        self.assertEqual(d["suspect_short_points"],0)
        self.assertGreater(d["saved_measurement_seconds"],0)
        self.assertEqual(runner.shutdown_result["status"],"confirmed")
