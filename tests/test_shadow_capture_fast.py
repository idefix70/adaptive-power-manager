"""Pure shadow runtime tests; timestamps and virtual feedback, no HA/device IO."""
from pathlib import Path
import sys
import types
import unittest

PACKAGE="adaptive_power_manager"
if PACKAGE not in sys.modules:
    pkg=types.ModuleType(PACKAGE)
    pkg.__path__=[str(Path(__file__).resolve().parents[1]/"custom_components"/PACKAGE)]
    sys.modules[PACKAGE]=pkg

from adaptive_power_manager.cascade import ShadowConfig,Cascade,ZERO
from adaptive_power_manager.shadow_fast import FastShadowCore,ShadowObservation,ComparisonEnergy

CFG=ShadowConfig(enabled=True,grid_entity="sensor.export",sign="export_positive",import_entity="sensor.import",
                 reserve_entity="input_number.reserve",zero_wait_s=5,caps=(1900.,2000.,2100.))
BASE=10000.


def obs(gross,t,stamp=None,pair=None,actual_import=False,reference=ZERO,reserve=50.):
    stamps=(BASE+t,BASE+t) if stamp is None else tuple(BASE+x for x in stamp)
    paired=stamps if pair is None else tuple(BASE+x for x in pair)
    return ShadowObservation(gross,stamps,paired,reserve,reference,actual_import)


class FastShadowTests(unittest.TestCase):
    def core(self):
        return FastShadowCore(CFG,Cascade())

    def tick(self,c,t,gross,**kw):
        return c.step(obs(gross,t,**kw),BASE+t,float(t))

    def test_only_complete_advancing_pair_can_raise(self):
        c=self.core()
        self.tick(c,0,1800)
        self.assertGreater(sum(c.levels),0)
        old=c.levels
        self.tick(c,1,2000,stamp=(1,0),pair=(0,0))
        self.assertEqual(c.levels,old)
        self.assertFalse(c.sample_fresh)
        self.tick(c,2,2000,stamp=(2,2))
        self.assertTrue(c.sample_fresh)
        self.assertEqual(c.accepted_pairs,2)
        self.assertGreater(sum(c.power),0)
        self.tick(c,3,2000,stamp=(2,2))
        self.assertFalse(c.sample_fresh)
        self.assertEqual(c.accepted_pairs,2)

    def test_sample_from_before_command_never_uses_future_levels(self):
        c=self.core()
        self.tick(c,0,1000)
        first=c.levels
        self.tick(c,1,2400,stamp=(.5,.5))
        self.assertAlmostEqual(c.packet.t,.5)
        self.assertEqual(c.packet.applied,first)
        old_packet=c.packet
        self.tick(c,2,2500,stamp=(.5,.5))
        self.assertIs(c.packet,old_packet)
        self.assertGreater(sum(c.power),sum(old_packet.power))

    def test_partial_report_import_and_stale_pair_zero_without_rotation(self):
        c=self.core()
        for t in range(0,22):
            self.tick(c,t,2400,stamp=(t-t%2,t-t%2))
        self.assertGreater(sum(c.power),0)
        self.assertTrue(c.cascade.cycle_heated)
        self.assertAlmostEqual(c._learned(),2)
        self.tick(c,22,-100,stamp=(22,20),pair=(20,20),actual_import=True)
        self.assertEqual(c.levels,ZERO)
        self.assertTrue(c.reported_import)
        for t in range(23,27):
            self.tick(c,t,1000,stamp=(22,20),pair=(20,20))
        self.assertEqual(c.status,"waiting_for_data")
        self.assertEqual(c.levels,ZERO)
        self.assertEqual(c.cascade.cycles,0)
        self.assertEqual(c.reason,"adaptive_pair_stale")
        # A new advancing 6s pair is observed after an adaptive timeout.
        self.tick(c,27,2400)
        self.assertGreater(c.accepted_pairs,10)
        self.assertEqual(c.cascade.cycles,0)

    def test_constant_surplus_and_round_robin_rotation(self):
        c=self.core()
        for t in range(0,90):
            self.tick(c,t,2400,stamp=(t-t%2,t-t%2))
        self.assertEqual(c.energy.legs["capture_fast"]["modeled_extra_import_wh"],0.)
        self.assertGreater(c.energy.legs["capture_fast"]["modeled_usable_capture_wh"],0.)
        self.assertTrue(c.cascade.cycle_heated)
        self.assertEqual(c.cascade.lead,1)
        for t in range(90,148):
            self.tick(c,t,0,stamp=(t-t%2,t-t%2))
        self.assertEqual(c.cascade.lead,2)
        self.assertEqual(c.cascade.cycles,1)
        self.tick(c,148,1500)
        self.assertGreater(c.targets[1],0)
        self.assertEqual(c.targets[0],0)

    def test_gap_and_clock_jump_break_comparison_intervals(self):
        c=self.core()
        for t in range(5):self.tick(c,t,500,reference=(100,0,0))
        self.assertEqual(c.energy.covered_s,4.)
        before=c.energy.covered_s
        self.tick(c,20,500,stamp=(19,19),reference=(200,0,0))
        self.assertEqual(c.energy.covered_s,before)
        self.assertEqual(c.levels,ZERO)
        self.assertEqual(c.cascade.cycles,0)
        self.assertGreater(c.gaps,0)
        c.step(obs(500,25),BASE+25,21.)
        self.assertEqual(c.energy.covered_s,before)

    def test_excessive_skew_and_future_timestamp_are_not_feedback(self):
        c=self.core()
        self.tick(c,0,2000)
        self.tick(c,1,2000,stamp=(2,2))
        self.assertEqual(c.levels,ZERO)
        self.assertEqual(c.reason,"future_grid_report")
        self.tick(c,3,2000,stamp=(1.1,3.))
        self.assertEqual(c.levels,ZERO)
        self.assertEqual(c.reason,"unmatched_or_old_feedback")
        self.assertEqual(c.accepted_pairs,1)

    def test_common_interval_energy_uses_previous_observation(self):
        c=self.core()
        self.tick(c,0,1000,reference=(200,0,0))
        self.tick(c,1,0,reference=(400,0,0))
        ledger=c.energy.data()
        self.assertEqual(ledger["covered_s"],1.)
        self.assertEqual(ledger["surplus_s"],1.)
        self.assertAlmostEqual(ledger["legs"]["reference"]["modeled_usable_capture_wh"],200/3600.,places=5)
        self.assertEqual(ledger["legs"]["reference"]["modeled_extra_import_wh"],0.)
        self.assertEqual(ledger["legs"]["capture_fast"]["export_wh"],ledger["legs"]["reference"]["export_wh"])

    def test_alternating_two_and_three_second_reports_no_held_rise(self):
        c=self.core()
        next_report=0
        stamp=0
        gross=0.
        for t in range(180):
            if t==next_report:
                stamp=t
                gross=3000. if t<90 else 500. if t<120 else 3400.
                next_report+=2 if (t%5==0) else 3
            old=c.levels
            self.tick(c,t,gross,stamp=(stamp,stamp))
            if not c.sample_fresh:
                self.assertTrue(all(new<=prev+1e-8 for new,prev in zip(c.levels,old)))
            if c.reported_import:
                self.assertEqual(c.levels,ZERO)
        self.assertIn(c._learned(),(2.,2.5,3.))
        self.assertGreater(c.accepted_pairs,50)
        self.assertGreater(c.energy.covered_s,170.)
        self.assertGreater(c.energy.legs["capture_fast"]["modeled_usable_capture_wh"],0.)

    def test_persistent_import_ledger_excludes_gaps_and_household_load(self):
        l=ComparisonEnergy()
        for _ in range(30):l.add(1.,-500.,50.,ZERO,(100.,0.,0.))
        d=l.data()["legs"]
        self.assertEqual(d["reference"]["modeled_extra_import_wh"],0.)
        self.assertAlmostEqual(d["capture_fast"]["modeled_extra_import_wh"],3000/3600,places=5)
        self.assertAlmostEqual(d["capture_fast"]["persistent_extra_import_wh"],1000/3600,places=5)
        l.gap()
        l.add(1.,-500.,50.,ZERO,(100.,0.,0.))
        self.assertAlmostEqual(l.data()["legs"]["capture_fast"]["persistent_extra_import_wh"],1000/3600,places=5)


if __name__=="__main__":
    unittest.main()
