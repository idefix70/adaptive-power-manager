"""Global single ownership marker, independent of channel mapping/database hash."""
from contextlib import contextmanager, closing
from pathlib import Path
import sqlite3
import json
import time

class LiveGuard:
    def __init__(self,path):
        self.path=Path(path)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path,timeout=5)) as db:
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db

    def initialize(self):
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS live_guard (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), run_id TEXT NOT NULL,
                mapping TEXT NOT NULL, state TEXT NOT NULL, reason TEXT NOT NULL)""")
            db.execute("UPDATE live_guard SET state='latched',reason='restart_or_reload' WHERE state='active'")
            db.execute("""CREATE TABLE IF NOT EXISTS live_alarm (
                singleton INTEGER PRIMARY KEY CHECK(singleton=1), details_json TEXT NOT NULL)""")
            row=db.execute("SELECT run_id,reason FROM live_guard WHERE singleton=1").fetchone()
            if row:
                db.execute("INSERT OR IGNORE INTO live_alarm VALUES(1,?)",(json.dumps(
                    {"code":"prior_live_interlock","reason":row[1],"run_id":row[0],"timestamp":time.time()}),))

    def get(self):
        with self._connect() as db:
            row=db.execute("SELECT run_id,mapping,state,reason FROM live_guard WHERE singleton=1").fetchone()
            return dict(zip(("run_id","mapping","state","reason"),row)) if row else None

    def reserve(self,run_id,mapping):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT singleton FROM live_guard").fetchone():
                raise RuntimeError("Live calibration interlocked")
            db.execute("INSERT INTO live_guard VALUES(1,?,?,'active','')",(run_id,mapping))

    def latch(self,run_id,reason):
        with self._connect() as db:
            if db.execute("UPDATE live_guard SET state='latched',reason=? WHERE run_id=?",(reason,run_id)).rowcount!=1:
                raise RuntimeError("Live guard ownership lost")

    def release(self,run_id,mapping):
        with self._connect() as db:
            if db.execute("DELETE FROM live_guard WHERE run_id=? AND mapping=?",(run_id,mapping)).rowcount!=1:
                raise RuntimeError("Live guard ownership lost")


    def get_alarm(self):
        with self._connect() as db:
            row=db.execute("SELECT details_json FROM live_alarm WHERE singleton=1").fetchone()
            return json.loads(row[0]) if row else None

    def set_alarm(self,details):
        with self._connect() as db:
            db.execute("INSERT INTO live_alarm VALUES(1,?) ON CONFLICT(singleton) DO UPDATE SET details_json=excluded.details_json",
                       (json.dumps(details,allow_nan=False),))

    def clear_alarm(self):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT singleton FROM live_guard").fetchone():
                raise RuntimeError("Live interlock requires recovery before alarm acknowledgement")
            db.execute("DELETE FROM live_alarm WHERE singleton=1")
