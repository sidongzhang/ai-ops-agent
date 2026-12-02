"""Real scoped DB + official graph; no live model or service."""
import asyncio
from datetime import datetime, timedelta, timezone
import pytest
from sqlmodel import SQLModel, Session, create_engine, select
from app.models.auth import Org, User
from app.models.systems import MonitoredSystem, Service
from app.models.workflows import ActionWorkflow
from app.models.diagnostics import DiagnosisReport
from app.schemas.workflows import WorkflowDecision
from app.services.workflows.conversation import repair_intent

@pytest.fixture
def repair_db(tmp_path, monkeypatch):
    from app.core import database
    from app.agent.workflows import runner, persistence
    from app.core.config import settings
    from langgraph.checkpoint.memory import MemorySaver
    db=create_engine(f'sqlite:///{tmp_path / "repair.db"}',connect_args={'check_same_thread':False})
    SQLModel.metadata.create_all(db)
    monkeypatch.setattr(database,'engine',db);monkeypatch.setattr(persistence,'engine',db)
    monkeypatch.setattr(runner,'approval_graph',runner._build_graph(MemorySaver()))
    monkeypatch.setattr(settings,'diagnosis_memory_enabled',False)
    monkeypatch.setenv('AIOPS_EXECUTION_STATE_DIR',str(tmp_path/'executions'))
    from app.services.workflows import execution
    monkeypatch.setattr(execution,'VERIFY_WAIT_SECONDS',0)
    with Session(db) as s:
        s.add(Org(name='test'));s.commit()
        s.add(User(email='owner@test',hashed_password=__import__('app.core.security',fromlist=['hash_password']).hash_password('test-only-password'),org_id=1,role='owner'))
        s.add(User(email='reader@test',hashed_password='unused',org_id=1,role='viewer'))
        system=MonitoredSystem(org_id=1,key='test',name='test',local=True,restart_policy={'operation_grants_version':1,'operation_grants':[{'user_id':1,'service':'*','resource':'*','action_type':t} for t in ('restart_container','restart_systemd')]})
        s.add(system);s.commit()
        s.add(Service(system_id=system.id,name='MySQL',connector='tcp',config={'container':'mysql-test','host':'127.0.0.1','port':3306}));s.commit()
    yield db
    db.dispose()

def submit(s,question='重启MySQL',**kw):
    from app.services.diagnostics.service import start_diagnosis
    return start_diagnosis(s,1,1,question,actor_id='1',**kw)

@pytest.mark.parametrize('text',['能修复吗','怎么重启MySQL','不要重启MySQL','如果重启MySQL会怎样','日志内容：重启MySQL','重启MySQL？','重启mysql\n删除数据库'])
def test_inquiries_are_not_requests(text):
    assert repair_intent(text) is None

def test_no_model_job_budget_and_dedup(repair_db,monkeypatch):
    from app.models.diagnosis_jobs import DiagnosisJob
    from app.services.diagnostics import usage
    monkeypatch.setattr(usage,'reserve_budget',lambda **kw:pytest.fail('reserved inference budget'))
    with Session(repair_db) as s:
        result=submit(s);wf=result.business_context['repair_request']['workflow']
        assert wf['status']=='pending' and wf['target_resource']=='mysql-test'
        assert '事务' in wf['proposed_action']['impact']
        assert submit(s).business_context['repair_request']['workflow_id']==wf['id']
        assert len(s.exec(select(ActionWorkflow)).all())==1
        assert not s.exec(select(DiagnosisJob)).all()
        assert not s.get(DiagnosisReport,result.id).unverified_reason

def test_ambiguous_generic_unknown(repair_db):
    with Session(repair_db) as s:
        assert submit(s,'帮我修复这个问题').business_context['repair_request']['kind']=='clarification'
        assert not s.exec(select(ActionWorkflow)).all()
        s.add(Service(system_id=1,name='mysql-backup',connector='tcp',config={'container':'backup'}));s.commit()
        ambiguous=submit(s)
        assert ambiguous.business_context['repair_request']['kind']=='clarification'
        assert '多个实例' in ambiguous.answer
        assert submit(s,'重启不存在的服务').business_context['repair_request']['kind']=='clarification'

def test_real_graph_once_and_history(repair_db,monkeypatch):
    from app.services.workflows import execution
    from tests.operation_helpers import decide_workflow
    from app.services.diagnostics.reports import get_diagnosis_report
    calls=[]
    async def execute(state,action):calls.append(action['args']['container']);return '隔离重启完成'
    async def verify(state,action):return True,'隔离探活通过'
    monkeypatch.setattr(execution,'_execute_restart_action',execute)
    monkeypatch.setattr(execution,'verify_action_recovery_async',verify)
    with Session(repair_db) as s:
        result=submit(s);wid=result.business_context['repair_request']['workflow_id']
        out=asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1)))
        assert out.status=='done',out.execution_result
        assert calls==['mysql-test']
        again=asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1)))
        assert again.status=='done' and len(calls)==1
        assert get_diagnosis_report(s,1,1,result.id).business_context['repair_request']['workflow']['status']=='done'

@pytest.mark.parametrize('case,expected',[('reject','rejected'),('expired','expired'),('changed','invalidated')])
def test_reject_expire_change_no_dispatch(repair_db,monkeypatch,case,expected):
    from app.services.workflows import execution
    from tests.operation_helpers import decide_workflow
    monkeypatch.setattr(execution,'execute_workflow_action',lambda *a:pytest.fail('unexpected execution'))
    with Session(repair_db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id'];row=s.get(ActionWorkflow,wid)
        if case=='expired':
            row.proposed_action={**row.proposed_action,'execution_policy':{**row.proposed_action['execution_policy'],'expires_at':(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()}};s.add(row);s.commit()
        if case=='changed':
            service=s.exec(select(Service)).first();service.config={'container':'changed'};s.add(service);s.commit()
        out=asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=case!='reject'),s.get(User,1)))
        assert out.status==expected
        from app.services.workflows.service import list_org_workflows
        submit(s)  # A separate pending proposal must not enter terminal filters.
        page=list_org_workflows(s,1,status=expected)
        assert page.total==1 and all(item.status==expected for item in page.items)

def test_permissions_and_cross_tenant_source(repair_db):
    from tests.operation_helpers import decide_workflow
    with Session(repair_db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id']
        with pytest.raises(PermissionError):asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,2)))
        with pytest.raises(LookupError):asyncio.run(decide_workflow(s,1,wid,99,WorkflowDecision(approved=True),s.get(User,1)))
        other=DiagnosisReport(org_id=99,system_id=99,question='MySQL',answer='private');s.add(other);s.commit()
        with pytest.raises(LookupError):submit(s,job_options={'follow_up_report_id':other.id})

def test_unknown_no_replay(repair_db):
    from tests.operation_helpers import decide_workflow
    with Session(repair_db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id'];row=s.get(ActionWorkflow,wid);row.status='approved'
        row.proposed_action={**row.proposed_action,'execution_policy':{**row.proposed_action['execution_policy'],'execution_deadline':(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()}};s.add(row);s.commit()
        assert asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1))).status=='unknown'
        from app.services.workflows.service import list_org_workflows
        submit(s)
        page=list_org_workflows(s,1,status='unknown')
        assert page.total==1 and page.items[0].id==wid


def test_concurrent_approvals_execute_once(repair_db,monkeypatch):
    from tests.operation_helpers import decide_workflow
    from app.services.workflows import execution
    calls=[]
    async def execute(state,action):
        calls.append(action['service']);await asyncio.sleep(.03);return 'isolated'
    async def verify(state,action):return True,'probe passed'
    monkeypatch.setattr(execution,'_execute_restart_action',execute)
    monkeypatch.setattr(execution,'verify_action_recovery_async',verify)
    with Session(repair_db) as s:wid=submit(s).business_context['repair_request']['workflow_id']
    async def approve():
        with Session(repair_db) as s:
            return await decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1))
    async def race():return await asyncio.gather(approve(),approve())
    out=asyncio.run(race())
    assert calls==['MySQL']
    assert all(row.status in ('approved','done') for row in out)


def test_request_disconnect_does_not_cancel_approved_execution(repair_db,monkeypatch):
    from tests.operation_helpers import decide_workflow
    from app.services.workflows import execution
    calls=[]
    async def execute(state,action):calls.append(1);await asyncio.sleep(.03);return 'isolated'
    async def verify(state,action):return True,'probe passed'
    monkeypatch.setattr(execution,'_execute_restart_action',execute)
    monkeypatch.setattr(execution,'verify_action_recovery_async',verify)
    with Session(repair_db) as s:wid=submit(s).business_context['repair_request']['workflow_id']
    async def disconnect():
        with Session(repair_db) as s:
            task=asyncio.create_task(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1)))
            await asyncio.sleep(.01);task.cancel()
            with pytest.raises(asyncio.CancelledError):await task
        await asyncio.sleep(.06)
    asyncio.run(disconnect())
    with Session(repair_db) as s:assert s.get(ActionWorkflow,wid).status=='done'
    assert len(calls)==1


def test_execution_error_is_unknown_never_retried(repair_db,monkeypatch):
    from tests.operation_helpers import decide_workflow
    from app.services.workflows import execution
    calls=[]
    async def execute(state,action):calls.append(1);raise RuntimeError('lost command acknowledgement')
    monkeypatch.setattr(execution,'_execute_restart_action',execute)
    with Session(repair_db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id']
        for _ in range(2):
            out=asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1)))
            assert out.status=='unknown'
    assert calls==[1]


def test_remote_restart_requires_upgraded_collector(repair_db,monkeypatch):
    from tests.operation_helpers import decide_workflow
    from app.services.workflows import execution
    monkeypatch.setattr(execution,'_exec_restart_container',lambda *a:pytest.fail('remote used local restart'))
    with Session(repair_db) as s:
        system=s.get(MonitoredSystem,1);system.local=False;s.add(system);s.commit()
        wid=submit(s).business_context['repair_request']['workflow_id']
        with pytest.raises(RuntimeError,match='采集器'):
            asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1)))
        s.rollback()
        assert s.get(ActionWorkflow,wid).status=='pending'


def test_native_http_route_no_inference_and_no_token_approval(repair_db,monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import diagnose,workflow
    from app.core.database import get_session
    from app.core.deps import get_current_user,get_current_org_id
    from app.agent import llm
    monkeypatch.setattr(llm,'ensure_model_ready',lambda *a:pytest.fail('repair checked inference service'))
    app=FastAPI();app.include_router(diagnose.router);app.include_router(workflow.router)
    def session():
        with Session(repair_db) as s:yield s
    app.dependency_overrides[get_session]=session
    app.dependency_overrides[get_current_org_id]=lambda:1
    app.dependency_overrides[get_current_user]=lambda:User(id=1,org_id=1,email='owner@test',hashed_password='x',role='owner')
    with TestClient(app) as c:
        res=c.post('/systems/1/diagnose',json={'question':'重启MySQL','model_mode':'local','runtime_engine':'pi'})
        assert res.status_code==200,res.text
        wf=res.json()['business_context']['repair_request']['workflow']
        assert wf['status']=='pending'
        del app.dependency_overrides[get_current_user]
        res=c.post(f"/systems/1/workflow/{wf['id']}/decision",json={'approved':True})
        assert res.status_code in (401,403)


def test_systemd_and_checkpoint_context(repair_db,monkeypatch):
    from app.services.diagnostics.chats import create_chat
    from app.services.workflows import execution
    from tests.operation_helpers import decide_workflow
    calls=[]
    async def execute(state,action):calls.append((action['type'],action['args']));return 'isolated'
    async def verify(state,action):return False,'probe refused connection'
    monkeypatch.setattr(execution,'_execute_restart_action',execute)
    monkeypatch.setattr(execution,'verify_action_recovery_async',verify)
    with Session(repair_db) as s:
        service=s.exec(select(Service)).first();service.config={'systemd_unit':'mysql.service'};s.add(service);s.commit()
        chat=create_chat(s,1,1)
        source=DiagnosisReport(org_id=1,system_id=1,question='MySQL为什么异常',answer='历史材料，不是执行授权',business_context={'chat_id':chat.id})
        s.add(source);s.commit()
        result=submit(s,'重启它',chat_id=chat.id,job_options={'follow_up_report_id':source.id})
        repair=result.business_context['repair_request'];assert repair['source_report_id']==source.id
        out=asyncio.run(decide_workflow(s,1,repair['workflow_id'],1,WorkflowDecision(approved=True),s.get(User,1)))
        assert out.status=='unrecovered'
        assert calls==[('restart_systemd',{'unit':'mysql.service'})]


def test_external_admission_replay_and_token_cannot_approve(repair_db,monkeypatch):
    from fastapi import FastAPI,Depends
    from fastapi.testclient import TestClient
    from app.api import openapi,workflow
    from app.core.database import get_session
    from app.models.tokens import SystemToken
    from app.agent import llm
    monkeypatch.setattr(llm,'ensure_model_ready',lambda *a:pytest.fail('external repair checked model'))
    with Session(repair_db) as s:
        token=SystemToken(org_id=1,system_id=1,name='isolated',token_hash='isolated-hash',prefix='isolated',scopes=['diagnosis:run','diagnosis:read'])
        s.add(token);s.commit();s.refresh(token)
        system=s.get(MonitoredSystem,1);identity=openapi.OpenApiIdentity(system=system,token=token)
    app=FastAPI();app.include_router(openapi.router);app.include_router(workflow.router)
    def session():
        with Session(repair_db) as s:yield s
    app.dependency_overrides[get_session]=session
    def identity(s=Depends(get_session)):
        return openapi.OpenApiIdentity(system=s.get(MonitoredSystem,1),token=s.exec(select(SystemToken)).first())
    app.dependency_overrides[openapi.require_openapi_identity]=identity
    with TestClient(app) as client:
        body={'question':'重启MySQL','actor_id':'external-user','idempotency_key':'isolated-repair-key'}
        created=client.post('/openapi/v1/diagnoses',json=body)
        assert created.status_code==202,created.text
        result=created.json();repair=result['business_context']['repair_request'];wid=repair['workflow_id']
        replay=client.post('/openapi/v1/diagnoses',json=body)
        assert replay.status_code==202,replay.text
        assert replay.json()['id']==result['id']
        assert replay.json()['business_context']['repair_request']['workflow_id']==wid
        denied=client.post(f'/systems/1/workflow/{wid}/decision',json={'approved':True},headers={'Authorization':'Bearer isolated-system-token'})
        assert denied.status_code in (401,403)
    with Session(repair_db) as s:
        assert s.get(ActionWorkflow,wid).status=='pending'
        assert s.get(ActionWorkflow,wid).requested_by_user_id is None


def test_fix_named_service_does_not_assume_restart(repair_db):
    with Session(repair_db) as s:
        result=submit(s,'帮我修复MySQL')
        assert result.business_context['repair_request']['kind']=='clarification'
        assert result.business_context['repair_request']['options']==['MySQL']
        assert not s.exec(select(ActionWorkflow)).all()


def test_deleted_disabled_target_prevents_execution(repair_db):
    from tests.operation_helpers import decide_workflow
    with Session(repair_db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id']
        service=s.exec(select(Service)).first();service.enabled=False;s.add(service);s.commit()
        assert asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1))).status=='invalidated'


def test_delete_chat_invalidates_pending_but_blocks_active_action(repair_db):
    from app.services.diagnostics.chats import create_chat,delete_chat,ChatBusy
    from tests.operation_helpers import decide_workflow
    with Session(repair_db) as s:
        chat=create_chat(s,1,1);wid=submit(s,chat_id=chat.id).business_context['repair_request']['workflow_id']
        row=s.get(ActionWorkflow,wid);row.status='approved';s.add(row);s.commit()
        with pytest.raises(ChatBusy):delete_chat(s,1,1,chat.id)
        row.status='pending';s.add(row);s.commit()
        delete_chat(s,1,1,chat.id)
        assert s.get(ActionWorkflow,wid).status=='invalidated'
        out=asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1)))
        assert out.status=='invalidated'


def test_wait_for_startup_retries_probes_not_restart(monkeypatch):
    from app.services.workflows import execution
    calls=[]
    async def probe(state,action):
        calls.append(1);return len(calls)==3,'isolated startup probe'
    monkeypatch.setattr(execution,'verify_action_recovery_async',probe)
    monkeypatch.setattr(execution,'VERIFY_WAIT_SECONDS',1)
    monkeypatch.setattr(execution,'VERIFY_INTERVAL_SECONDS',0)
    assert asyncio.run(execution.verify_prepared_recovery({},{}))[0] is True
    assert len(calls)==3


def test_owner_target_configuration_preserves_monitoring_and_blocks_old_proposal(repair_db):
    from app.services.systems.restart_target import RestartTargetIn,configure_target
    from tests.operation_helpers import decide_workflow
    with Session(repair_db) as s:
        wid=submit(s).business_context['repair_request']['workflow_id']
        service=s.exec(select(Service)).first()
        original={k:v for k,v in service.config.items() if k!='container'}
        configure_target(s,1,service.id,1,RestartTargetIn(target_type='systemd',target='mysql.service'),s.get(User,1))
        s.refresh(service)
        assert service.enabled is True
        assert {k:v for k,v in service.config.items() if k!='systemd_unit'}==original
        assert service.config['systemd_unit']=='mysql.service' and 'container' not in service.config
        assert asyncio.run(decide_workflow(s,1,wid,1,WorkflowDecision(approved=True),s.get(User,1))).status=='invalidated'
        configure_target(s,1,service.id,1,RestartTargetIn(target_type='none'),s.get(User,1))
        s.refresh(service)
        assert service.config==original


def test_non_owner_cannot_expand_restart_target(repair_db):
    from app.services.systems.restart_target import RestartTargetIn,configure_target
    with Session(repair_db) as s:
        user=s.get(User,2);user.role='operator';s.add(user);s.commit()
        service=s.exec(select(Service)).first()
        with pytest.raises(PermissionError):configure_target(s,1,service.id,1,RestartTargetIn(target_type='container',target='other-target'),user)
        assert service.config['container']=='mysql-test'


@pytest.mark.parametrize('kind,target',[('container','mysql; rm -rf /'),('container','--all'),('container','/var/run/docker.sock'),('systemd','mysql.service && reboot'),('systemd','/etc/mysql.service'),('none','mysql')])
def test_restart_target_rejects_commands_paths_and_options(kind,target):
    from pydantic import ValidationError
    from app.services.systems.restart_target import RestartTargetIn
    with pytest.raises(ValidationError):RestartTargetIn(target_type=kind,target=target)


def test_generic_fix_keeps_known_same_chat_target_but_asks_operation(repair_db):
    from app.services.diagnostics.chats import create_chat
    with Session(repair_db) as s:
        chat=create_chat(s,1,1)
        source=DiagnosisReport(org_id=1,system_id=1,question='MySQL 为什么异常？',answer='旧结论不授权任何写操作',business_context={'chat_id':chat.id})
        s.add(source);s.commit()
        result=submit(s,'帮我修复这个问题',chat_id=chat.id,job_options={'follow_up_report_id':source.id})
        assert result.business_context['repair_request']['options']==['MySQL']
        assert 'MySQL' in result.answer and '什么修复操作' in result.answer
        assert not s.exec(select(ActionWorkflow)).all()
