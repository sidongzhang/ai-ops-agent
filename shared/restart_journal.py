"""Durable restart claims. A recorded start is never executed a second time.

SQLite cannot atomically commit an OS restart. An interrupted start therefore
remains unknown; this journal deliberately favours missed work over duplicates.
"""
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from uuid import uuid4
from contextlib import contextmanager


def digest(payload):
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()


class RestartJournal:
    def __init__(self, path):
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)')
            db.execute('INSERT OR IGNORE INTO identity VALUES (1,?)',(uuid4().hex,))
            db.execute('CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, phase TEXT NOT NULL, detail TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS health (id INTEGER PRIMARY KEY, updated REAL NOT NULL)')
        os.chmod(self.path,0o600)

    @contextmanager
    def connect(self):
        db=sqlite3.connect(self.path,timeout=3,isolation_level='IMMEDIATE')
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA busy_timeout=3000')
        try:
            with db:yield db
        finally:db.close()

    def identity(self):
        # Exercise a real commit before advertising writable durable storage.
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO health VALUES (1,?)',(time.time(),))
            return db.execute('SELECT value FROM identity WHERE id=1').fetchone()[0]

    def get(self, operation_id):
        with self.connect() as db:
            row=db.execute('SELECT phase,detail FROM operations WHERE id=?',(operation_id,)).fetchone()
            return {'phase':row[0],'detail':row[1]} if row else {'phase':'unknown','detail':'本地记录未找到，不能据此认定未执行。'}

    def accept(self, envelope):
        oid=envelope['operation_id']
        if len(oid)!=32 or any(c not in '0123456789abcdef' for c in oid):raise ValueError('invalid operation id')
        if envelope['journal_id']!=self.identity():raise ValueError('执行记录身份不匹配')
        fingerprint=digest(envelope)
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT fingerprint,phase,detail FROM operations WHERE id=?',(oid,)).fetchone()
            if old:
                if old[0]!=fingerprint:raise ValueError('相同操作编号绑定了不同参数')
                return False,{'phase':old[1],'detail':old[2]}
            now=time.time()
            if not now < float(envelope['expires_at']) <= now+125:raise ValueError('派发期限已过或无效')
            db.execute('INSERT INTO operations VALUES (?,?,?,?,?,?)',(oid,fingerprint,'accepted','采集器已持久接收',now,now))
        return True,self.get(oid)

    def start(self, oid, expires_at=None):
        if expires_at is not None and time.time()>=float(expires_at):
            self.finish(oid,'failed','接收后已超过启动期限，未执行')
            return False
        with self.connect() as db:
            return db.execute("UPDATE operations SET phase='executing', updated=? WHERE id=? AND phase='accepted'",(time.time(),oid)).rowcount==1

    def finish(self, oid, phase, detail):
        assert phase in ('succeeded','failed','unknown')
        with self.connect() as db:
            db.execute('UPDATE operations SET phase=?,detail=?,updated=? WHERE id=?',(phase,str(detail)[:4000],time.time(),oid))

    def cleanup(self):
        with self.connect() as db:
            # Unresolved and interrupted records are intentionally never aged out.
            db.execute("DELETE FROM operations WHERE phase IN ('succeeded','failed') AND updated<?",(time.time()-90*86400,))


def journal_path(identity, *, local=False):
    root=Path(os.environ.get('AIOPS_EXECUTION_STATE_DIR',str(Path.home()/'.local/share/aiops/executions')))
    suffix='platform' if local else hashlib.sha256(identity.encode()).hexdigest()[:20]
    return root/suffix/'restarts.sqlite3'
