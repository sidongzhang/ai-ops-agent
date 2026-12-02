"""Failure injection: real SQLite/SQLModel, protocol, no OS or model actions."""
import asyncio
import json
import sys
import time
from pathlib import Path
from uuid import uuid4
import pytest
from sqlmodel import Session,select
from tests.test_conversation_repair import repair_db, submit
from app.models.auth import User
from app.models.workflows import ActionWorkflow
from app.models.restart_executions import RestartExecution
from app.models.systems import MonitoredSystem,Service
from app.models.collectors import Collector
from app.services.workflows import reliable
from app.schemas.workflows import WorkflowDecision
from tests.operation_helpers import decide_workflow
from app.core.shared_path import ensure_shared_path
ensure_shared_path()
from restart_journal import RestartJournal
sys.path.insert(0,str(Path(__file__).resolve().parents[2]/'collector'))
from reliable_restart import RestartProtocol,_active


def envelope(store):
    return {'operation_id':uuid4().hex,'journal_id':store.identity(),'expires_at':time.time()+120,
        'action':{'type':'restart_container','service':'MySQL','args':{'container':'test'}},'system_id':1,'org_id':1}

def test_journal_dedup_binding_expiry_and_restart(tmp_path):
    path=tmp_path/'state'/'journal.db';store=RestartJournal(path);env=envelope(store)
    assert store.accept(env)[0] is True
    assert store.start(env['operation_id']) is True
    reopened=RestartJournal(path)
    assert reopened.identity()==store.identity()
    assert reopened.accept(env)[0] is False
    with pytest.raises(ValueError,match='不同参数'):reopened.accept({**env,'action':{'type':'restart_systemd'}})
    with pytest.raises(ValueError,match='期限'):reopened.accept({**envelope(store),'expires_at':time.time()-1})
    with pytest.raises(ValueError,match='身份'):reopened.accept({**envelope(store),'journal_id':'0'*32})

def test_journal_concurrent_claim_once(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    store=RestartJournal(tmp_path/'journal.db');env=envelope(store)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _:store.accept(env)[0],range(8)))==1

def test_unresolved_not_cleaned(tmp_path):
    store=RestartJournal(tmp_path/'j.db');old=time.time()-100*86400
    one=envelope(store);two=envelope(store)
    for env in (one,two):store.accept(env)
    store.finish(two['operation_id'],'succeeded','done')
    with store.connect() as db:db.execute('UPDATE operations SET updated=?',(old,))
    store.cleanup()
    assert store.get(one['operation_id'])['phase']=='accepted'
    assert store.get(two['operation_id'])['phase']=='unknown'

class Socket:
    def __init__(self,fail_after=None):self.events=[];self.fail_after=fail_after
    async def send(self,text):
        if self.fail_after is not None and len(self.events)>=self.fail_after:raise ConnectionError('lost')
        self.events.append(json.loads(text))

def test_collector_lost_result_reconnect_queries_no_reexecution(tmp_path,monkeypatch):
    monkeypatch.setenv('AIOPS_EXECUTION_STATE_DIR',str(tmp_path))
    protocol=RestartProtocol('test-key');env=envelope(protocol.journal);socket=Socket(fail_after=1);calls=[]
    def execute(*args,**kwargs):calls.append(1);return {'ok':True,'result':'done'}
    async def run():
        await protocol.handle({'cmd':'restart_execute','args':env},socket,lambda:{},execute)
        await asyncio.gather(*list(_active.values()))
        assert protocol.journal.get(env['operation_id'])['phase']=='succeeded'
        other=RestartProtocol('test-key');new=Socket()
        await other.handle({'cmd':'restart_status','args':{'operation_id':env['operation_id'],'journal_id':env['journal_id']}},new,lambda:{},execute)
        assert new.events[-1]['phase']=='succeeded'
        await other.handle({'cmd':'restart_execute','args':env},new,lambda:{},execute)
    asyncio.run(run());assert calls==[1]

def test_collector_crash_window_unknown_not_replayed(tmp_path,monkeypatch):
    monkeypatch.setenv('AIOPS_EXECUTION_STATE_DIR',str(tmp_path))
    protocol=RestartProtocol('test');env=envelope(protocol.journal)
    protocol.journal.accept(env);protocol.journal.start(env['operation_id'])
    sock=Socket()
    async def run():
        await protocol.handle({'cmd':'restart_status','args':env},sock,lambda:{},lambda *a,**k:pytest.fail('replayed'))
        assert sock.events[-1]['phase']=='unknown'
        await protocol.handle({'cmd':'restart_execute','args':env},sock,lambda:{},lambda *a,**k:pytest.fail('replayed'))
    asyncio.run(run())

def test_collector_storage_failure_denies_execution(tmp_path,monkeypatch):
    monkeypatch.setenv('AIOPS_EXECUTION_STATE_DIR',str(tmp_path))
    protocol=RestartProtocol('test');env=envelope(protocol.journal)
    monkeypatch.setattr(protocol.journal,'accept',lambda *a:(_ for _ in ()).throw(OSError('disk full')))
    sock=Socket()
    asyncio.run(protocol.handle({'cmd':'restart_execute','args':env},sock,lambda:{},lambda *a,**k:pytest.fail('executed without commit')))
    assert sock.events[-1]['phase']=='unknown'

def queued(db):
    with Session(db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id'];wf=s.get(ActionWorkflow,wid)
        system=s.get(MonitoredSystem,1)
        from app.services.descriptors.builder import system_to_descriptor
        descriptor=system_to_descriptor(system,s.exec(select(Service)).all())
        from app.services.workflows.confirmation import confirm
        asyncio.run(confirm(s,wf,system,s.get(User,1)))
        wf.status='approved';wf.approved_by_user_id=1;s.add(wf)
        oid=reliable.prepare(s,wf,descriptor);s.commit()
        return oid,wid

def test_never_sent_recovers_once_and_local_verifies(repair_db,monkeypatch):
    from app.services.workflows import execution
    calls=[]
    async def execute(*a):calls.append(1);return 'isolated success'
    async def verify(*a):return True,'isolated probe'
    monkeypatch.setattr(execution,'_execute_restart_action',execute)
    monkeypatch.setattr(execution,'verify_action_recovery_async',verify)
    oid,wid=queued(repair_db)
    async def run():
        await asyncio.gather(reliable.dispatch(oid),reliable.dispatch(oid))
        await reliable.reconcile_one(oid)
        await reliable.reconcile_one(oid)
    asyncio.run(run())
    with Session(repair_db) as s:
        assert s.get(RestartExecution,oid).phase=='completed'
        assert s.get(ActionWorkflow,wid).status=='done'
    assert calls==[1]

def test_sending_crash_never_replays(repair_db,monkeypatch):
    oid,wid=queued(repair_db)
    with Session(repair_db) as s:
        row=s.get(RestartExecution,oid);row.phase='sending';s.add(row);s.commit()
    from app.services.workflows import execution
    monkeypatch.setattr(execution,'_execute_restart_action',lambda *a:pytest.fail('replayed'))
    asyncio.run(reliable.reconcile_one(oid))
    with Session(repair_db) as s:
        assert s.get(RestartExecution,oid).phase=='unknown'
        assert s.get(ActionWorkflow,wid).status=='unknown'

def test_queued_expiry_and_config_change_no_dispatch(repair_db,monkeypatch):
    from datetime import timedelta
    oid,wid=queued(repair_db)
    with Session(repair_db) as s:
        row=s.get(RestartExecution,oid);row.expires_at=reliable.now()-timedelta(seconds=1);s.add(row);s.commit()
    asyncio.run(reliable.dispatch(oid))
    with Session(repair_db) as s:assert s.get(RestartExecution,oid).phase=='expired'
    oid,wid=queued(repair_db)
    with Session(repair_db) as s:
        svc=s.exec(select(Service)).first();svc.config={'container':'changed'};s.add(svc);s.commit()
    asyncio.run(reliable.dispatch(oid))
    with Session(repair_db) as s:assert s.get(RestartExecution,oid).phase=='invalidated'

def test_unknown_blocks_new_target_until_explicit_ack(repair_db):
    oid,wid=queued(repair_db)
    with Session(repair_db) as s:
        row=s.get(RestartExecution,oid);reliable.finish(s,row,'unknown','lost','unknown')
        other=submit(s).business_context['repair_request']['workflow_id']
        with pytest.raises(ValueError,match='未核实'):
            asyncio.run(decide_workflow(s,1,other,1,WorkflowDecision(approved=True),s.get(User,1)))
        s.rollback()
        with pytest.raises(PermissionError):reliable.acknowledge_unknown(s,s.get(ActionWorkflow,wid),s.get(User,2),'已人工核实无进行中的旧操作，知悉重复风险')
        reliable.acknowledge_unknown(s,s.get(ActionWorkflow,wid),s.get(User,1),'已人工核实无进行中的旧操作，知悉重复风险')
        assert s.get(ActionWorkflow,wid).status=='unknown'

def test_old_collector_and_cross_collector_progress(repair_db,monkeypatch):
    with Session(repair_db) as s:
        system=s.get(MonitoredSystem,1);system.local=False;s.add(system)
        c=Collector(org_id=1,system_id=1,name='old',token_hash='test');s.add(c);s.commit();cid=c.id
    monkeypatch.setattr(reliable.manager,'is_connected',lambda c:c==cid)
    monkeypatch.setattr(reliable.manager,'restart_capabilities',{})
    with Session(repair_db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id']
        with pytest.raises(RuntimeError,match='未升级'):
            asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1)))
        s.rollback()
    monkeypatch.setattr(reliable.manager,'restart_capabilities',{cid:'a'*32})
    oid,wid=queued(repair_db)
    with Session(repair_db) as s:
        row=s.get(RestartExecution,oid);row.phase='sending';s.add(row);s.commit()
    for collector,identity in ((cid+1,'a'*32),(cid,'b'*32)):
        reliable.observe_progress(collector,{'operation_id':oid,'journal_id':identity,'phase':'succeeded'})
    with Session(repair_db) as s:assert s.get(RestartExecution,oid).phase=='sending'

def test_general_restart_channels_denied(repair_db):
    from app.services.collectors.exec import execute_collector_command
    from app.schemas.collectors import CollectorExecRequest
    from ws_client import _handle_command
    for cmd in ('restart_container','restart_systemd'):
        assert _handle_command(cmd,{},{} )['ok'] is False
        with Session(repair_db) as s:
            with pytest.raises(PermissionError):asyncio.run(execute_collector_command(s,1,1,CollectorExecRequest(cmd=cmd)))


def test_remote_protocol_end_to_end_and_same_collector_verification(repair_db,tmp_path,monkeypatch):
    from app.services.workflows import execution
    protocol=RestartProtocol('isolated-remote');calls=[]
    with Session(repair_db) as s:
        system=s.get(MonitoredSystem,1);system.local=False;s.add(system)
        collector=Collector(org_id=1,system_id=1,name='new',token_hash='isolated');s.add(collector);s.commit();cid=collector.id
    class Replies:
        async def send(self,raw):
            data=json.loads(raw);reliable.observe_progress(cid,data);reliable.manager.resolve(data,cid)
    class Commands:
        async def send_json(self,data):
            def execute(cmd,args,descriptor,**kw):calls.append((cmd,args));return {'ok':True,'result':'isolated restart'}
            if data['cmd']=='health_check':
                reliable.manager.resolve({'request_id':data['request_id'],'ok':True,'result':[{'name':'MySQL','ok':True,'detail':'probe'}]},cid)
            else:await protocol.handle(data,Replies(),lambda:{},execute)
    monkeypatch.setattr(reliable.manager,'_conns',{cid:Commands()})
    monkeypatch.setattr(reliable.manager,'restart_capabilities',{cid:protocol.journal.identity()})
    monkeypatch.setattr(execution,'engine',repair_db)
    async def run():
        with Session(repair_db) as s:
            wid=submit(s).business_context['repair_request']['workflow_id']
            result=await decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1))
            assert result.status=='done',result.execution_result
            assert result.execution['collector_id']==cid
            phases=[e['phase'] for e in result.execution['timeline']]
            assert all(p in phases for p in ('queued','sending','accepted','executing','succeeded','verifying','completed')),phases
            assert result.execution['verification']
            await reliable.reconcile_one(result.execution['operation_id'])
    asyncio.run(run())
    assert len(calls)==1


def test_actual_child_crash_after_os_effect_never_reexecuted(tmp_path,monkeypatch):
    """Crash a separate disposable process after a fake side effect, not a live service."""
    import subprocess
    monkeypatch.setenv('AIOPS_EXECUTION_STATE_DIR',str(tmp_path))
    protocol=RestartProtocol('crash');env=envelope(protocol.journal)
    marker=tmp_path/'effect'
    script='''import json,os,sys
from restart_journal import RestartJournal
j=RestartJournal(sys.argv[1]);e=json.loads(sys.argv[2]);j.accept(e);j.start(e['operation_id'])
with open(sys.argv[3],'w') as f:f.write('effect happened');f.flush();os.fsync(f.fileno())
os._exit(19)
'''
    import os
    childenv={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[2]/'shared')}
    result=subprocess.run([sys.executable,'-c',script,str(protocol.journal.path),json.dumps(env),str(marker)],env=childenv)
    assert result.returncode==19 and marker.read_text()=='effect happened'
    sock=Socket()
    asyncio.run(protocol.handle({'cmd':'restart_execute','args':env},sock,lambda:{},lambda *a,**kw:pytest.fail('executed twice')))
    asyncio.run(protocol.handle({'cmd':'restart_status','args':env},sock,lambda:{},lambda *a,**kw:pytest.fail('executed twice')))
    assert sock.events[-1]['phase']=='unknown'


def test_service_page_creates_approval_without_executing(repair_db,monkeypatch):
    from app.services.systems.lifecycle import execute_registered_service_restart
    from app.services.workflows import execution
    monkeypatch.setattr(execution,'_execute_restart_action',lambda *a:pytest.fail('executed on application'))
    with Session(repair_db) as s:
        result=asyncio.run(execute_registered_service_restart(s,1,1,'MySQL',s.get(User,1)))
        assert result.workflow_id and s.get(ActionWorkflow,result.workflow_id).status=='pending'
        assert not s.exec(select(RestartExecution)).all()


def test_database_write_failure_never_transmits(repair_db,monkeypatch):
    from app.services.workflows import execution
    oid,wid=queued(repair_db)
    monkeypatch.setattr(execution,'_execute_restart_action',lambda *a:pytest.fail('executed before durable claim'))
    original=Session.commit
    def fail(db):raise OSError('injected platform commit failure')
    monkeypatch.setattr(Session,'commit',fail)
    with pytest.raises(OSError):asyncio.run(reliable.dispatch(oid))
    monkeypatch.setattr(Session,'commit',original)
    with Session(repair_db) as s:assert s.get(RestartExecution,oid).phase=='queued'


def test_changed_journal_never_switches_or_dispatches(repair_db,monkeypatch):
    oid,wid=queued(repair_db)
    class MissingIdentity:
        def identity(self):return 'different'
    monkeypatch.setattr(reliable,'journal',lambda:MissingIdentity())
    asyncio.run(reliable.dispatch(oid))
    with Session(repair_db) as s:assert s.get(RestartExecution,oid).phase=='invalidated'


def test_periodic_local_recovery_does_not_mistake_reconciler_for_executor(repair_db):
    from datetime import timedelta
    oid,wid=queued(repair_db)
    with Session(repair_db) as s:
        row=s.get(RestartExecution,oid)
        reliable.journal().accept(row.envelope);reliable.journal().start(oid)
        row.phase='executing';row.sent_at=reliable.now()-timedelta(seconds=121);s.add(row);s.commit()
    async def run():
        await reliable.reconcile()
        await asyncio.gather(*list(reliable._running.values()))
    asyncio.run(run())
    with Session(repair_db) as s:
        assert s.get(RestartExecution,oid).phase=='unknown'
        assert s.get(ActionWorkflow,wid).status=='unknown'


def test_new_connection_cannot_inherit_old_restart_capability():
    from app.services.realtime.websocket import ConnectionManager
    manager=ConnectionManager();manager.restart_capabilities[1]='old'
    class Connection:
        async def accept(self):pass
    asyncio.run(manager.connect(1,Connection()))
    assert 1 not in manager.restart_capabilities
