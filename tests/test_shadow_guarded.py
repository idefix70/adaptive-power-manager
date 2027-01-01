"""Pure clocks, no actual device calls and no private database fixtures."""
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from test_hardware_pv_cascade_optimization import fixture
from adaptive_power_manager.shadow_guarded import Leg,Vector,GuardedShadow,valid_vector,EVENT,ROTATION
from adaptive_power_manager.shadow_fast import ShadowObservation
from adaptive_power_manager.cascade import ShadowConfig,ZERO
from adaptive_power_manager.hardware_pv_cascade_live import RISE_W
from adaptive_power_manager.live_config import CONFIRMATIONS


def vector(t,gross=2600.,reserve=50.,voltage=(230.,)*3,stamp=None,imp=False):
    a=t-.1 if stamp is None else stamp
    return Vector(float(t),gross,reserve,voltage,(a,)*15,(a-.1,)*2,imp)


class GuardedCoreTests(unittest.TestCase):
    def setUp(self):self.case,_=fixture()
    def leg(self,policy="adaptive_guarded"):
        return Leg(self.case,policy,50.)

    def test_idle_import_and_reserve(self):
        for gross,imp in ((0.,False),(-100.,False),(30.,False),(2000.,True)):
            l=self.leg()
            for t in range(70):l.step(vector(t,gross,imp=imp),15)
            self.assertEqual(l.levels,list(ZERO));self.assertFalse(l.qualified)
            self.assertEqual(l.cascade.cycles,0)
            self.assertEqual(l.stats["positive_commands"],0)
            self.assertEqual(l.data()["metrics"]["capture_pct"],0. if gross>50 else None)

    def test_stable_comparison_sequential_caps_and_rotation(self):
        ref=self.leg("restart");adapt=self.leg()
        for t in range(220):
            for l in (ref,adapt):
                l.step(vector(t,2600. if 5<=t<150 else 0.),15)
                for a in l.actions:
                    p=a["phase"]-1;x=a["new_pct"];old=a["old_pct"]
                    self.assertLessEqual(x,self.case.plan.levels[p])
                    if x>old:
                        self.assertTrue(all(l.active[q-1]==self.case.plan.levels[q-1]
                                            for q in l.cascade.order[:l.cascade.order.index(p+1)]))
                        self.assertLessEqual(l.watts(p,x,l.maxv[p])-l.watts(p,old,l.maxv[p]),RISE_W+1e-6)
                        self.assertGreaterEqual(t,5)
                        if a["adaptive_voltage"]:self.assertGreaterEqual(t,35)
        self.assertGreater(adapt.stats["adaptive_rises"],0)
        self.assertGreater(adapt.stats["modeled_usable_capture_wh"],ref.stats["modeled_usable_capture_wh"])
        self.assertEqual(ref.cascade.lead,2);self.assertEqual(adapt.cascade.lead,2)
        self.assertTrue(adapt.data()["modeled_zero_confirmed"])

    def test_partial_reports_and_downside_disable_adaptive(self):
        l=self.leg()
        for t in range(100):l.step(vector(t),15)
        self.assertTrue(l.qualified)
        l.step(vector(100,1900.),15)
        self.assertFalse(l.qualified)
        for t in range(101,154):l.step(vector(t,1900.),15)
        self.assertFalse(l.qualified)
        # Reused pair at current tick cannot authorize another rise.
        current=vector(154,2400.,stamp=152.9)
        l.step(current,15)
        self.assertFalse(any(a["new_pct"]>a["old_pct"] for a in l.actions))
        self.assertFalse(l.qualified)

    def test_invalid_vectors(self):
        for v in (vector(10,stamp=0.),vector(10,stamp=11.),
                  vector(10,voltage=(251.,230.,230.)),replace(vector(10),grid=(3.,9.)),
                  replace(vector(10),electrical=(9.9,)*14)):
            self.assertFalse(valid_vector(v,self.case))
        self.assertTrue(valid_vector(vector(10),self.case))

    def test_report_before_command_uses_previous_model(self):
        l=self.leg()
        for t in range(12):
            l.step(vector(t),15)
            if any(a["new_pct"]>a["old_pct"] for a in l.actions):
                p=l.actions[0]["phase"]-1
                self.assertEqual(l.at(p,t-.01),0.)
                break
        else:self.fail("no rise")

    def test_interruption_never_rotates_or_counts_unknown_interval(self):
        l=self.leg()
        for t in range(80):l.step(vector(t),15)
        self.assertTrue(l.qualified)
        total=l.stats["covered_s"]
        l.interrupt()
        self.assertFalse(l.qualified);self.assertFalse(l.data()["modeled_zero_confirmed"])
        l.step(vector(1000),15)
        self.assertEqual(l.stats["covered_s"],total)
        self.assertEqual(l.cascade.cycles,0)
        self.assertFalse(any(l.levels))


class GuardedAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_reports_only_model_output_and_archive(self):
        case,_=fixture();events=[]
        cfg=ShadowConfig(enabled=True,grid_entity="sensor.export",sign="export_positive",caps=case.plan.base.caps)
        data={k:True for k in CONFIRMATIONS}
        profile=case.profile.metadata()
        data.update({k:v for k,v in profile.items() if k!="limits"})
        for p,values in profile["limits"].items():data.update({k+p:v for k,v in values.items()})
        def store(w,event,details):events.append((event,details))
        async def db(f,*a):return f(*a)
        manager=SimpleNamespace(entry=SimpleNamespace(data={"live_profile":data}),limit=95.,margin=2.,
            live=SimpleNamespace(busy=False),_sim_task=None,db=SimpleNamespace(observer_event=store),_db=db)
        runner=GuardedShadow()
        shadow=SimpleNamespace(config=cfg,status="active",reason=None)
        base=10000.
        async def tick(t,gross):
            wall=base+t
            stamps=(wall-.2,)*2
            shadow.observation=ShadowObservation(gross,stamps,stamps,50.,ZERO,False,wall,float(t))
            readings={f"{k}{p}":SimpleNamespace(value=230. if k=="vp" else 0.,reported=wall-.1)
                      for p in (1,2,3) for k in ("slp","ilp","wp","ap","vp")}
            await runner.update(manager,shadow,readings,wall,float(t))
        with patch("adaptive_power_manager.shadow_guarded.load_shadow_evidence",return_value=case) as load:
            for t in range(90):await tick(t,2600.)
            self.assertEqual(load.call_count,1)
            self.assertEqual(runner.status,"active")
            self.assertTrue(runner.summary["no_hardware_commands"])
            self.assertTrue(runner.summary["strategies"]["adaptive_guarded"]["qualified"])
            for t in range(90,125):await tick(t,0.)
            self.assertEqual(runner.rotation["adaptive_guarded"],(2,1))
            self.assertTrue(any(event==ROTATION for event,_ in events))
            manager.live.busy=True
            await tick(125,2600.)
            self.assertEqual(runner.status,"blocked")
            self.assertEqual(runner.summary["strategies"]["adaptive_guarded"]["modeled_output_pct"],list(ZERO))
            self.assertFalse(runner.summary["strategies"]["adaptive_guarded"]["modeled_zero_confirmed"])
            self.assertTrue(all(event in (EVENT,ROTATION) for event,_ in events))
