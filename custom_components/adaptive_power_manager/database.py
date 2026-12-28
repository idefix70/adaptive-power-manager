"""Local SQLite stores; call exclusively in an executor from Home Assistant."""
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3

def utc(ts):
    return datetime.fromtimestamp(ts,timezone.utc).isoformat()

def js(value):
    return json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":"))

class Database:
    def __init__(self, path):
        self.path=Path(path)
        self.observer=self.path/"observer.db"
        self.calibration=self.path/"calibration.db"

    @contextmanager
    def connect(self,path):
        with closing(sqlite3.connect(path,timeout=5)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def initialize(self):
        self.path.mkdir(parents=True,exist_ok=True)
        with self.connect(self.observer) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS phase_samples (
                id INTEGER PRIMARY KEY, ts_utc TEXT NOT NULL, phase INTEGER NOT NULL,
                reason TEXT NOT NULL, slp REAL NOT NULL, ilp REAL NOT NULL, wp REAL NOT NULL, ap REAL NOT NULL,
                vp REAL, temp_buffer_bottom REAL, temp_buffer_top REAL, temp_delta_top_minus_bottom REAL,
                details_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS diagnostic_events (
                id INTEGER PRIMARY KEY, ts_utc TEXT NOT NULL, source_key TEXT NOT NULL, event_type TEXT NOT NULL,
                details_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS observer_runs (
                id INTEGER PRIMARY KEY, ts_utc TEXT NOT NULL, event_type TEXT NOT NULL, details_json TEXT NOT NULL);
            """)
        with self.connect(self.calibration) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS calibration_runs (
                id TEXT PRIMARY KEY, started_utc TEXT NOT NULL, ended_utc TEXT,
                mode TEXT NOT NULL CHECK(mode IN ('simulation','live')),
                status TEXT NOT NULL, reason TEXT, details_json TEXT NOT NULL DEFAULT '{}');
            CREATE TABLE IF NOT EXISTS calibration_points (
                run_id TEXT NOT NULL REFERENCES calibration_runs(id), phase INTEGER NOT NULL,
                stage TEXT NOT NULL, target REAL NOT NULL, summary_json TEXT NOT NULL, raw_json TEXT NOT NULL,
                PRIMARY KEY(run_id,phase,target));
            CREATE TABLE IF NOT EXISTS calibration_attempts (
                run_id TEXT NOT NULL REFERENCES calibration_runs(id), phase INTEGER NOT NULL,
                stage TEXT NOT NULL, target REAL NOT NULL, status TEXT NOT NULL,
                reason TEXT, details_json TEXT NOT NULL, raw_json TEXT NOT NULL,
                PRIMARY KEY(run_id,phase,target));
            CREATE TABLE IF NOT EXISTS calibration_curves (
                run_id TEXT NOT NULL REFERENCES calibration_runs(id), phase INTEGER NOT NULL,
                knots_json TEXT NOT NULL, PRIMARY KEY(run_id,phase));
            CREATE TABLE IF NOT EXISTS current_live_curve (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), run_id TEXT NOT NULL REFERENCES calibration_runs(id));
            """)
            # Additive migration of v0.1.0; retain old measurements and run IDs.
            if "details_json" not in {r[1] for r in db.execute("PRAGMA table_info(calibration_runs)")}:
                db.execute("ALTER TABLE calibration_runs ADD COLUMN details_json TEXT NOT NULL DEFAULT '{}'")
            db.execute("UPDATE calibration_runs SET status='interrupted',ended_utc=?,reason='Restart' WHERE status='running'",
                        (datetime.now(timezone.utc).isoformat(),))
    def observer_event(self,ts,kind,data):
        with self.connect(self.observer) as db:
            db.execute("INSERT INTO observer_runs(ts_utc,event_type,details_json) VALUES(?,?,?)",(utc(ts),kind,js(data)))
    def observe(self,samples,diagnostics,heartbeat):
        with self.connect(self.observer) as db:
            for s in samples:
                db.execute("""INSERT INTO phase_samples(ts_utc,phase,reason,slp,ilp,wp,ap,vp,
                            temp_buffer_bottom,temp_buffer_top,temp_delta_top_minus_bottom,details_json)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                           (utc(s["ts"]),s["phase"],s["reason"],s["slp"],s["ilp"],s["wp"],s["ap"],s["voltage_v"],
                            s["bottom"],s["top"],s["delta"],js(s)))
            for d in diagnostics:
                db.execute("INSERT INTO diagnostic_events(ts_utc,source_key,event_type,details_json) VALUES(?,?,?,?)",
                           (utc(d["ts"]),d["key"],d["kind"],js(d["details"])))
            if heartbeat:
                db.execute("INSERT INTO observer_runs(ts_utc,event_type,details_json) VALUES(?,'heartbeat',?)",
                           (utc(heartbeat["ts"]),js(heartbeat)))
    def begin_simulation(self,run_id,ts,details=None):
        with self.connect(self.calibration) as db:
            db.execute("INSERT INTO calibration_runs(id,started_utc,mode,status,details_json) VALUES(?,?,'simulation','running',?)",
                       (run_id,utc(ts),js(details or {})))
    def simulation_point(self,run_id,p,stage,target,summary,rows,attempt=None):
        if not rows or any(r.get("mode")!="simulation" for r in rows):
            raise ValueError("Only synthetic measurements allowed")
        with self.connect(self.calibration) as db:
            if db.execute("SELECT mode,status FROM calibration_runs WHERE id=?",(run_id,)).fetchone()!=("simulation","running"):
                raise ValueError("Not a running simulation")
            db.execute("INSERT INTO calibration_points VALUES(?,?,?,?,?,?)",
                       (run_id,p,stage,target,js(summary),js(rows)))
            if attempt is not None:
                self._attempt(db,run_id,attempt,"accepted",None)

    @staticmethod
    def _attempt(db,run_id,attempt,status,reason):
        db.execute("INSERT INTO calibration_attempts VALUES(?,?,?,?,?,?,?,?)",
                   (run_id,attempt["phase"],attempt["stage"],attempt["target"],status,reason,
                    js(attempt["details"]),js(attempt["raw"])))

    def failed_attempt(self,run_id,attempt,status,reason):
        """Persist post-settle raw evidence only after shutdown attempt."""
        if status not in ("failed","aborted"):
            raise ValueError("Invalid attempt status")
        with self.connect(self.calibration) as db:
            if db.execute("SELECT status FROM calibration_runs WHERE id=?",(run_id,)).fetchone()!=("running",):
                raise ValueError("Run is not active")
            self._attempt(db,run_id,attempt,status,reason)

    def end_simulation(self,run_id,ts,status,reason="",curves=None,details=None):
        """Simulation results can NEVER become a current live curve."""
        with self.connect(self.calibration) as db:
            row=db.execute("SELECT mode,status,details_json FROM calibration_runs WHERE id=?",(run_id,)).fetchone()
            if row is None or row[:2]!=("simulation","running"):
                raise ValueError("Not a running simulation")
            if status not in ("completed","aborted","failed"):
                raise ValueError("Invalid simulation status")
            if status=="completed":
                sequenced_run="virtual_safety" in json.loads(row[2])
                if sequenced_run or details and "virtual_safety" in details:
                    if (details or {}).get("virtual_safety",{}).get("shutdown",{}).get("status")!="confirmed":
                        raise ValueError("Virtual shutdown not confirmed")
                if curves is None or set(curves)!={1,2,3}:
                    raise ValueError("All three simulated curves required")
                db.executemany("INSERT INTO calibration_curves VALUES(?,?,?)",
                               [(run_id,p,js(curve)) for p,curve in curves.items()])
            if details is not None:
                db.execute("UPDATE calibration_runs SET details_json=? WHERE id=?", (js(details),run_id))
            db.execute("UPDATE calibration_runs SET ended_utc=?,status=?,reason=? WHERE id=?",
                       (utc(ts),status,reason,run_id))


    def begin_live(self,run_id,ts,details):
        with self.connect(self.calibration) as db:
            db.execute("INSERT INTO calibration_runs(id,started_utc,mode,status,details_json) VALUES(?,?,'live','running',?)",
                       (run_id,utc(ts),js(details)))

    def live_point(self,run_id,p,stage,target,summary,rows,attempt=None):
        if not rows or any(r.get("mode")!="live" for r in rows):
            raise ValueError("Only real samples allowed in live calibration")
        if summary.get("live_safety",{}).get("shutdown",{}).get("status")!="confirmed":
            raise ValueError("Point shutdown not confirmed")
        with self.connect(self.calibration) as db:
            if db.execute("SELECT mode,status FROM calibration_runs WHERE id=?",(run_id,)).fetchone()!=("live","running"):
                raise ValueError("Not a running live calibration")
            db.execute("INSERT INTO calibration_points VALUES(?,?,?,?,?,?)",
                       (run_id,p,stage,target,js(summary),js(rows)))
            if attempt is not None:
                self._attempt(db,run_id,attempt,"accepted",None)


    def end_live(self,run_id,ts,status,reason,curves,details):
        """Atomic candidate-curve storage; selector only for a fully checked,
        successfully stopped live run. Never promotes simulation rows."""
        if status not in ("completed","aborted","failed"):
            raise ValueError("Invalid live status")
        with self.connect(self.calibration) as db:
            if db.execute("SELECT mode,status FROM calibration_runs WHERE id=?",(run_id,)).fetchone()!=("live","running"):
                raise ValueError("Not a running live calibration")
            if status=="completed":
                if details.get("shutdown",{}).get("status")!="confirmed":
                    raise ValueError("Final shutdown not confirmed")
                if curves is None or set(curves)!={1,2,3} or any(not v for v in curves.values()):
                    raise ValueError("Incomplete live curves")
                for p in (1,2,3):
                    coarse={r[0] for r in db.execute("SELECT target FROM calibration_points WHERE run_id=? AND phase=? AND stage='coarse'",(run_id,p))}
                    if coarse!=set(range(0,101,5)):
                        raise ValueError("Incomplete live coarse calibration")
                db.executemany("INSERT INTO calibration_curves VALUES(?,?,?)",
                               [(run_id,p,js(curve)) for p,curve in curves.items()])
                quality=details.get("quality",{})
                if (quality.get("status")=="checked" and
                        quality.get("measurement_timing",{}).get("suspect_short_points",0)==0):
                    db.execute("INSERT INTO current_live_curve(singleton,run_id) VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET run_id=excluded.run_id",(run_id,))
            db.execute("UPDATE calibration_runs SET ended_utc=?,status=?,reason=?,details_json=? WHERE id=?",
                       (utc(ts),status,reason,js(details),run_id))
