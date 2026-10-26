"""Durable dispatch and read-only reconciliation of approved restart operations.

Only queued -> sending may transmit an execution request. That transition is
committed BEFORE network/OS I/O. All other recovery paths query, never resend.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import update, delete, case
from sqlmodel import Session, select
from app.models.restart_executions import RestartExecution
from app.models.workflows import ActionWorkflow
from app.models.auth import User
from app.models.systems import MonitoredSystem
from app.services.realtime.websocket import manager
from app.core.shared_path import ensure_shared_path
ensure_shared_path()
from restart_journal import RestartJournal, journal_path

_running={}
_verifying=set()
_next_probe={}
_active_local=set()
TERMINAL={'completed','unrecovered','failed','expired','invalidated'}
BLOCKING={'queued','sending','accepted','executing','succeeded','verifying','unknown'}


def now():return datetime.now(timezone.utc)
def aware(value):return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value
def engine():
    from app.core.database import engine as db
    return db

def journal():return RestartJournal(journal_path('',local=True))

def view(db, workflow_id):
    from app.models.audit import AuditLog
    row=db.exec(select(RestartExecution).where(RestartExecution.workflow_id==workflow_id)).first()
    if row is None:return None
    events=db.exec(select(AuditLog).where(AuditLog.target_type=='restart_execution',AuditLog.target_id==row.id).order_by(AuditLog.created_at).limit(30)).all()
    return {'operation_id':row.id,'phase':row.phase,'collector_id':row.collector_id,
        'journal_id':row.journal_id,'created_at':row.created_at.isoformat(),
        'expires_at':row.expires_at.isoformat(),'sent_at':row.sent_at.isoformat() if row.sent_at else None,
        'updated_at':row.updated_at.isoformat(),'detail':row.detail,'verification':row.verification,
        'risk_acknowledged':row.acknowledged_by is not None,
        'timeline':[{'phase':e.status,'at':e.created_at.isoformat()} for e in events]}


def audit_phase(db,row,phase):
    from app.services.audit import record_audit_event
    record_audit_event(db,org_id=row.org_id,system_id=row.system_id,
        actor_type='platform',actor_id='restart-executor',event_type='restart.phase',
        target_type='restart_execution',target_id=row.id,status=phase,
        input={},output={'workflow_id':row.workflow_id,'collector_id':row.collector_id})


def prepare(db, workflow, descriptor):
    from app.services.collectors.exec import select_online_collector
    from app.services.workflows.conversation import binding
    from app.services.systems.restart import resolve_registered_restart_target
    action=workflow.proposed_action
    target=resolve_registered_restart_target(descriptor,action)
    collector_id=None
    if descriptor.get('local'):
        identity=journal().identity()
    else:
        collector=select_online_collector(db,workflow.system_id)
        if not collector or not manager.is_connected(collector.id):raise RuntimeError('采集器未连接，不能批准重启')
        collector_id=collector.id
        identity=manager.restart_capabilities.get(collector_id)
        if not identity:raise RuntimeError('采集器未升级或持久记录不可用；请先升级，监控可继续使用')
    namespace='local' if collector_id is None else f'system:{workflow.system_id}'
    resource=f'{namespace}:{action["type"]}:{target.get("container") or target.get("unit")}'
    active=db.exec(select(RestartExecution).where(RestartExecution.resource==resource,
        RestartExecution.phase.in_(BLOCKING),RestartExecution.acknowledged_by.is_(None))).first()
    if active:raise ValueError('该目标有执行中或未核实的操作；请先查看原操作，未知时确认风险后重新申请审批')
    legacy=db.exec(select(ActionWorkflow).where(ActionWorkflow.system_id==workflow.system_id,
        ActionWorkflow.status=='unknown',ActionWorkflow.id!=workflow.id,
        ActionWorkflow.target_resource==(target.get('container') or target.get('unit')))).all()
    for prior in legacy:
        record=db.exec(select(RestartExecution).where(RestartExecution.workflow_id==prior.id)).first()
        if record is None or record.acknowledged_by is None:
            raise ValueError(f'原操作 #{prior.id} 结果未知，请先在审批中心核实并确认风险')
    oid=uuid4().hex
    expires=now()+timedelta(seconds=120)
    safe_action={'type':action['type'],'service':action['service'],'args':{
        k:v for k,v in action.get('args',{}).items() if k in ('container','unit')}}
    envelope={'operation_id':oid,'journal_id':identity,'expires_at':expires.timestamp(),
        'org_id':workflow.org_id,'system_id':workflow.system_id,'action':safe_action}
    row=RestartExecution(id=oid,workflow_id=workflow.id,org_id=workflow.org_id,
        system_id=workflow.system_id,collector_id=collector_id,journal_id=identity,
        binding=binding(descriptor,action),resource=resource,envelope=envelope,
        expires_at=expires,detail='审批通过，等待派发')
    db.add(row)
    db.flush() # same transaction as approval; failures grant no authority
    audit_phase(db,row,'queued')
    return row.id


def finish(db,row,phase,detail,workflow_status=None):
    if row.phase!=phase:audit_phase(db,row,phase)
    row.phase=phase;row.detail=str(detail)[:4000];row.updated_at=now();db.add(row)
    workflow=db.get(ActionWorkflow,row.workflow_id)
    if workflow_status and workflow:
        workflow.status=workflow_status;workflow.execution_result=row.detail
        workflow.updated_at=now()
        if phase in TERMINAL:workflow.executed_at=now()
        db.add(workflow)
    db.commit()


def observe_progress(collector_id, data):
    with Session(engine()) as db:
        row=db.get(RestartExecution,data.get('operation_id',''))
        if not row or row.collector_id!=collector_id or row.journal_id!=data.get('journal_id'):return
        if row.phase in TERMINAL or row.phase=='queued' or row.acknowledged_by is not None:return
        phase=data.get('phase')
        if phase not in {'accepted','executing','succeeded','failed','unknown'}:return
        rank={'sending':0,'unknown':0,'accepted':1,'executing':2,'succeeded':3,'verifying':4}
        if phase!='unknown' and rank.get(phase,3)<rank.get(row.phase,0):return
        if row.phase in ('succeeded','verifying') and phase=='unknown':return
        detail=str(data.get('detail',''))[:4000]
        finish(db,row,phase,detail,'unknown' if phase=='unknown' else 'error' if phase=='failed' else 'approved')


def _descriptor(db,row):
    from app.services.descriptors.builder import system_to_descriptor
    from app.repositories.systems import list_enabled_services_for_system
    system=db.get(MonitoredSystem,row.system_id)
    return system,system_to_descriptor(system,list_enabled_services_for_system(db,row.system_id))


async def dispatch(oid):
    from app.services.systems.restart import has_restart_permission
    from app.services.workflows.conversation import binding
    with Session(engine()) as db:
        row=db.get(RestartExecution,oid)
        if not row or row.phase!='queued':return
        workflow=db.get(ActionWorkflow,row.workflow_id)
        if now()>=aware(row.expires_at):
            finish(db,row,'expired','批准后超过2分钟尚未发送，已作废，请重新申请','expired');return
        system,descriptor=_descriptor(db,row)
        user=db.get(User,workflow.approved_by_user_id) if workflow else None
        try:
            if not workflow or workflow.status!='approved' or not user or user.org_id!=row.org_id or user.role not in ('owner','operator') or not has_restart_permission(user,system):
                raise RuntimeError('审批权限已失效')
            if row.binding!=binding(descriptor,workflow.proposed_action):raise RuntimeError('目标配置已变化')
            if row.collector_id is None:
                if row.journal_id!=journal().identity():raise RuntimeError('本机记录身份已变化')
            elif not manager.is_connected(row.collector_id):return # still never sent; may wait until deadline
            elif manager.restart_capabilities.get(row.collector_id)!=row.journal_id:
                raise RuntimeError('原采集器记录身份已变化或存储不可用')
        except Exception as exc:
            finish(db,row,'invalidated',str(exc)+'，不会执行，请重新申请','invalidated');return
        claimed=db.execute(update(RestartExecution).where(RestartExecution.id==oid,
            RestartExecution.phase=='queued').values(phase='sending',sent_at=now(),updated_at=now(),detail='已开始派发，等待持久接收确认')).rowcount
        if claimed==1:audit_phase(db,row,'sending')
        db.commit() # write-ahead claim: NEVER execute without a successful commit
        if claimed!=1:return
        envelope=row.envelope
        collector_id=row.collector_id
    try:
        if collector_id is None:
            await local_execute(oid,envelope,descriptor)
        else:
            ws=manager._conns.get(collector_id)
            if not ws:raise RuntimeError('派发时原采集器已离线')
            await asyncio.wait_for(ws.send_json({'cmd':'restart_execute','args':envelope,'request_id':uuid4().hex}),timeout=10)
    except BaseException:
        with Session(engine()) as db:
            row=db.get(RestartExecution,oid)
            if row and row.phase in ('sending','accepted','executing'):
                finish(db,row,'unknown','派发或执行结果未确认；仅核实记录，不会重新发重启','unknown')
        raise


async def local_execute(oid,envelope,descriptor):
    _active_local.add(oid)
    try:await _local_execute(oid,envelope,descriptor)
    finally:_active_local.discard(oid)


async def _local_execute(oid,envelope,descriptor):
    from app.services.workflows.execution import _execute_restart_action
    store=journal()
    fresh,result=store.accept(envelope)
    if not fresh:return
    if not store.start(oid,envelope['expires_at']):return
    with Session(engine()) as db:finish(db,db.get(RestartExecution,oid),'executing','本机开始执行')
    try:
        result=await _execute_restart_action({'descriptor':descriptor,'system_id':envelope['system_id']},envelope['action'])
        store.finish(oid,'succeeded',result)
    except BaseException:
        try:store.finish(oid,'unknown','本机执行或结果记录未确认，禁止自动重试')
        except Exception:pass
        raise
    with Session(engine()) as db:finish(db,db.get(RestartExecution,oid),'succeeded',result)


async def verify(oid):
    if oid in _verifying:return
    _verifying.add(oid)
    try:
        with Session(engine()) as db:
            row=db.get(RestartExecution,oid)
            if not row or row.phase not in ('succeeded','verifying'):return
            workflow=db.get(ActionWorkflow,row.workflow_id)
            system,descriptor=_descriptor(db,row)
            action=workflow.proposed_action
            # Never switch the verification collector either.
            state={'descriptor':descriptor,'system_id':row.system_id,'collector_id':row.collector_id,
                'collector_journal_id':row.journal_id}
            finish(db,row,'verifying',row.detail)
        from app.services.workflows.execution import verify_prepared_recovery, verification_summary
        recovered,detail=await verify_prepared_recovery(state,action)
        with Session(engine()) as db:
            row=db.get(RestartExecution,oid)
            if row.phase in ('succeeded','verifying'):
                row.verification=detail[:2000]
                finish(db,row,'completed' if recovered else 'unrecovered',
                    row.detail+'\n'+verification_summary(recovered,detail),'done' if recovered else 'unrecovered')
                from app.services.audit import record_audit_event
                record_audit_event(db,org_id=row.org_id,system_id=row.system_id,actor_type='platform',
                    actor_id='restart-executor',event_type='workflow.executed',target_type='workflow',
                    target_id=str(row.workflow_id),status='done' if recovered else 'unrecovered',
                    input={},output={'operation_id':oid,'verification':detail[:2000]},commit=True)
    finally:_verifying.discard(oid)


async def reconcile_one(oid):
    with Session(engine()) as db:
        row=db.get(RestartExecution,oid)
        if not row or row.phase in TERMINAL or row.acknowledged_by is not None:return
        phase=row.phase
        if phase=='queued':pass
        elif phase in ('succeeded','verifying'):pass
        elif row.collector_id is None:
            try:
                store=journal()
                result=store.get(oid) if store.identity()==row.journal_id else {'phase':'unknown','detail':'本机记录身份变化'}
                if result['phase'] in ('executing','accepted') and (oid in _active_local or
                    now()-aware(row.sent_at or row.created_at)<timedelta(seconds=120)):return
                if result['phase'] in ('executing','accepted'):result={'phase':'unknown','detail':'原本机执行方已失联，执行结果未知'}
                finish(db,row,result['phase'],result['detail'],
                    'unknown' if result['phase']=='unknown' else 'error' if result['phase']=='failed' else None)
            except Exception:finish(db,row,'unknown','本机记录不可用，执行结果未知','unknown')
            return
        else:
            collector_id=row.collector_id
            identity=row.journal_id
            if not manager.is_connected(collector_id) or manager.restart_capabilities.get(collector_id)!=identity:
                if now()-aware(row.updated_at)>timedelta(seconds=120):finish(db,row,'unknown','原采集器未确认结果，等待核实；不自动重发','unknown')
                return
    if phase=='queued':
        await dispatch(oid)
    elif phase in ('succeeded','verifying'):
        await verify(oid)
    else:
        import time
        if _next_probe.get(oid,0)>time.monotonic():return
        _next_probe[oid]=time.monotonic()+15
        try:
            result=await asyncio.wait_for(manager.send_command(collector_id,'restart_status',{'operation_id':oid,'journal_id':identity},timeout=5),timeout=6)
            observe_progress(collector_id,result)
        except Exception:
            with Session(engine()) as db:
                row=db.get(RestartExecution,oid)
                if row and now()-aware(row.updated_at)>timedelta(seconds=120):
                    finish(db,row,'unknown','结果核实暂不可用，不会重新执行','unknown')


async def reconcile():
    with Session(engine()) as db:
        ids=list(db.exec(select(RestartExecution.id).where(RestartExecution.phase.notin_(TERMINAL),
            RestartExecution.acknowledged_by.is_(None)).order_by(case((RestartExecution.phase=='queued',0),
                (RestartExecution.phase.in_(('succeeded','verifying')),1),else_=2),RestartExecution.updated_at).limit(100)).all())
        db.execute(delete(RestartExecution).where(RestartExecution.phase.in_(TERMINAL),
            RestartExecution.updated_at<now()-timedelta(days=90)))
        db.commit()
    for oid in ids:
        if oid in _running:continue
        async def run(key):
            try:await reconcile_one(key)
            except Exception:pass # durable state retained; never turn this into replay
            finally:_running.pop(key,None)
        if len(_running)>=8:break
        _running[oid]=asyncio.create_task(run(oid))


def acknowledge_unknown(db,workflow,current_user,note):
    from app.services.systems.restart import has_restart_permission
    from app.services.audit import record_audit_event
    system=db.get(MonitoredSystem,workflow.system_id)
    if current_user.org_id!=workflow.org_id or current_user.role not in ('owner','operator') or not has_restart_permission(current_user,system):
        raise PermissionError('没有该系统的重启授权')
    row=db.exec(select(RestartExecution).where(RestartExecution.workflow_id==workflow.id)).first()
    if row is None and workflow.status=='unknown':
        row=RestartExecution(id=uuid4().hex,workflow_id=workflow.id,org_id=workflow.org_id,
            system_id=workflow.system_id,journal_id='legacy-unavailable',binding='',
            resource='legacy:'+str(workflow.id),phase='unknown',envelope={},
            detail='升级前的操作结果未知，无可查询的采集器持久记录',expires_at=now())
        db.add(row)
    if not row or row.phase!='unknown':raise ValueError('仅可处理结果未知的操作')
    if len(note.strip())<8:raise ValueError('请填写核实情况及再次重启可能重复执行的风险，至少8字')
    row.acknowledged_by=current_user.id;row.acknowledgment=note[:1000];row.updated_at=now();db.add(row)
    record_audit_event(db,org_id=workflow.org_id,system_id=workflow.system_id,actor_type='user',
        actor_id=str(current_user.id),event_type='restart.unknown_acknowledged',target_type='workflow',
        target_id=str(workflow.id),input={'note':note[:1000]},output={'operation_id':row.id,'original_status':'unknown'})
    db.commit()
