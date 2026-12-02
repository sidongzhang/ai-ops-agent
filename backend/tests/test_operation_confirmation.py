"""Real DB and injected faults; no model or OS write operations."""
import asyncio
import time
from datetime import datetime, timezone, timedelta
from uuid import uuid4
import pytest
from fastapi import HTTPException
from sqlmodel import Session, select
from tests.test_conversation_repair import repair_db, submit
from app.core.security import hash_password
from app.core.config import settings
from app.models.auth import User
from app.models.systems import MonitoredSystem
from app.models.workflows import ActionWorkflow
from app.models.operation_confirmations import OperationConfirmation, OperationPasswordGuard
from app.schemas.workflows import WorkflowDecision
from app.services.workflows.service import decide_workflow
from app.services.workflows import confirmation as c, reliable

@pytest.fixture
def secured(repair_db):
    with Session(repair_db) as db:
        user=db.get(User,1);user.hashed_password=hash_password('test-only-password');db.add(user)
        system=db.get(MonitoredSystem,1)
        system.restart_policy={'operation_grants_version':1,'operation_grants':[
            {'user_id':1,'service':'MySQL','resource':'mysql-test','action_type':'restart_container'}]}
        db.add(system);db.commit()
    return repair_db

def wf(db):
    result=submit(db)
    return db.get(ActionWorkflow,result.business_context['repair_request']['workflow_id'])

def decision(row,password='test-only-password'):
    return WorkflowDecision(approved=True,password=password,binding=c.binding(row))

def test_password_failures_persist_and_expire(secured):
    for _ in range(5):
        with Session(secured) as db:
            with pytest.raises(HTTPException) as failure:c.password_check(db,db.get(User,1),'wrong')
            assert failure.value.status_code==403
    with Session(secured) as db:
        with pytest.raises(HTTPException) as failure:c.password_check(db,db.get(User,1),'test-only-password')
        assert failure.value.status_code==429
        guard=db.get(OperationPasswordGuard,1);guard.window_start=datetime.now(timezone.utc)-timedelta(seconds=601);db.add(guard);db.commit()
        c.password_check(db,db.get(User,1),'test-only-password')
        assert db.get(OperationPasswordGuard,1).failures==0

def test_owner_cross_target_action_and_org_boundaries(secured):
    with Session(secured) as db:
        system=db.get(MonitoredSystem,1);user=db.get(User,1)
        action={'type':'restart_container','service':'MySQL','target_resource':'mysql-test'}
        assert c.permits(system,user,action)
        assert not c.permits(system,user,{**action,'service':'Kafka'})
        assert not c.permits(system,user,{**action,'type':'restart_systemd'})
        user.org_id=123;assert not c.permits(system,user,action)
        user.org_id=1;system.restart_policy={};assert not c.permits(system,user,action)

@pytest.mark.parametrize('password',['','wrong'])
def test_old_endpoint_and_bad_password_never_prepare(secured,password,monkeypatch):
    monkeypatch.setattr(reliable,'prepare',lambda *a:pytest.fail('executed'))
    with Session(secured) as db:
        row=wf(db)
        with pytest.raises(HTTPException):asyncio.run(decide_workflow(db,1,row.id,1,decision(row,password),db.get(User,1)))
        assert not db.exec(select(OperationConfirmation)).all()
        assert db.get(ActionWorkflow,row.id).status=='pending'

def test_confirm_execute_once_and_revocation(secured,monkeypatch):
    sent=[]
    async def dispatch(oid):sent.append(oid)
    monkeypatch.setattr(reliable,'dispatch',dispatch)
    with Session(secured) as db:
        row=wf(db)
        result=asyncio.run(decide_workflow(db,1,row.id,1,decision(row),db.get(User,1)))
        assert result.status=='approved'
        conf=db.exec(select(OperationConfirmation)).one()
        asyncio.run(decide_workflow(db,1,row.id,1,decision(row),db.get(User,1)))
        assert len(sent)==1 and 'password' not in str(conf.claims)
        system=db.get(MonitoredSystem,1);system.restart_policy={'operation_grants':[]};db.add(system);db.commit()
        with pytest.raises(PermissionError,match='撤销'):asyncio.run(c.validate_dispatch(db,row,system))

def test_changed_target_after_display_denied(secured):
    with Session(secured) as db:
        row=wf(db);body=decision(row);row.target_resource='changed';db.add(row);db.commit()
        with pytest.raises(ValueError,match='目标或参数'):asyncio.run(decide_workflow(db,1,row.id,1,body,db.get(User,1)))
        assert not db.exec(select(OperationConfirmation)).all()

def test_old_queued_without_confirmation_cannot_send(secured,monkeypatch):
    async def no(*a):pytest.fail('sent')
    monkeypatch.setattr(reliable,'local_execute',no)
    with Session(secured) as db:
        row=wf(db);row.status='approved';db.add(row)
        from app.services.descriptors.builder import system_to_descriptor
        from app.repositories.systems import list_enabled_services_for_system
        oid=reliable.prepare(db,row,system_to_descriptor(db.get(MonitoredSystem,1),list_enabled_services_for_system(db,1)));db.commit()
    asyncio.run(reliable.dispatch(oid))
    with Session(secured) as db:
        from app.models.restart_executions import RestartExecution
        assert db.get(RestartExecution,oid).phase=='invalidated'

def issuer(monkeypatch):
    monkeypatch.setattr(settings,'operation_issuers','{"test":{"secret":"'+'a'*32+'","verify_url":"http://127.0.0.1:1/verify"}}')

def claims(row,system):
    return {**c.challenge(row,system),'actor_id':'svom-user','nonce':uuid4().hex,'purpose':'confirm','iat':int(time.time()),'exp':int(time.time())+120}

@pytest.mark.parametrize('change',[{'system_code':'other'},{'workflow_id':999},{'binding':'bad'},{'purpose':'verify'},{'exp':0}])
def test_external_bound_and_expiring(secured,monkeypatch,change):
    issuer(monkeypatch)
    with Session(secured) as db:
        row=wf(db);system=db.get(MonitoredSystem,1)
        with pytest.raises(PermissionError):asyncio.run(c.confirm(db,row,system,None,proof=c.sign({**claims(row,system),**change},'a'*32)))
        assert not db.exec(select(OperationConfirmation)).all()

def test_external_replay_actor_and_dispatch_revalidation(secured,monkeypatch):
    issuer(monkeypatch);probes=[]
    async def valid(system,record):probes.append(record.id)
    monkeypatch.setattr(c,'remote_valid',valid)
    with Session(secured) as db:
        row=wf(db);system=db.get(MonitoredSystem,1);payload=claims(row,system);proof=c.sign(payload,'a'*32)
        one=asyncio.run(c.confirm(db,row,system,None,proof=proof));db.commit()
        assert asyncio.run(c.confirm(db,row,system,None,proof=proof)).id==one.id
        with pytest.raises(PermissionError):asyncio.run(c.confirm(db,row,system,None,proof=c.sign({**payload,'actor_id':'other'},'a'*32)))
        asyncio.run(c.validate_dispatch(db,row,system));assert len(probes)==2
        row.proposed_action={**row.proposed_action,'args':{'container':'other'}}
        with pytest.raises(PermissionError,match='参数已变化'):asyncio.run(c.validate_dispatch(db,row,system))

def test_callback_down_denies_confirmation(secured,monkeypatch):
    issuer(monkeypatch)
    with Session(secured) as db:
        row=wf(db);system=db.get(MonitoredSystem,1)
        with pytest.raises(PermissionError,match='无法确认'):asyncio.run(c.confirm(db,row,system,None,proof=c.sign(claims(row,system),'a'*32)))
        assert not db.exec(select(OperationConfirmation)).all()

def test_migration_does_not_restore_implicit_owner_or_revoked_grants(secured):
    with Session(secured) as db:
        system=db.get(MonitoredSystem,1);system.restart_policy={'authorized_user_ids':[1,2]};db.add(system);db.commit()
        c.migrate_explicit_grants(db);db.refresh(system);assert {g['user_id'] for g in c.policy(system)}=={2}
        system.restart_policy={**system.restart_policy,'operation_grants':[]};db.add(system);db.commit();c.migrate_explicit_grants(db);db.refresh(system);assert c.policy(system)==[]
