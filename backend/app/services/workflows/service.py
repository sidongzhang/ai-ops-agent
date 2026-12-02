"""Application service layer for approval workflows."""
import json
from datetime import datetime, timezone

from sqlmodel import Session

from app.agent.workflows.runner import resume_workflow, start_workflow
from app.models.auth import User
from app.models.workflows import ActionWorkflow
from app.repositories.systems import list_enabled_services_for_system
from app.repositories.workflows import (
    count_workflows_for_org,
    get_workflow_for_org,
    list_workflows_for_org,
    list_workflows_for_system,
)
from app.schemas import WorkflowDecision, WorkflowOut, WorkflowStart
from app.schemas.workflows import WorkflowPageOut
from app.services.descriptors.builder import system_to_descriptor
from app.services.audit import record_audit_event
from app.services.systems.restart import annotate_restart_action
from app.services.systems.service import require_system
from app.services.workflows.actions import list_action_catalog, normalize_action
from app.models.systems import MonitoredSystem
from sqlmodel import select


def _system_names(session: Session, system_ids: set[int]) -> dict[int, str]:
    if not system_ids:
        return {}
    rows = session.exec(select(MonitoredSystem).where(MonitoredSystem.id.in_(system_ids))).all()
    return {row.id: row.name for row in rows}


def to_workflow_out(workflow: ActionWorkflow, *, system_name: str = "") -> WorkflowOut:
    from app.services.workflows.conversation import recover_stale_execution
    # Callers pass attached ORM rows; reads reconcile only expired/unknown state.
    from sqlalchemy.orm import object_session
    db = object_session(workflow)
    if db is not None:
        recover_stale_execution(db, workflow)
    from app.services.workflows.reliable import view
    proposed_action = normalize_action(workflow.proposed_action)
    return WorkflowOut(
        id=workflow.id,
        system_id=workflow.system_id,
        system_name=system_name,
        thread_id=workflow.thread_id,
        status=workflow.status,
        question=workflow.question,
        diagnosis=workflow.diagnosis,
        proposed_action=proposed_action,
        requested_by_user_id=workflow.requested_by_user_id,
        approved_by_user_id=workflow.approved_by_user_id,
        target_service=workflow.target_service,
        target_resource=workflow.target_resource,
        execution_mode=workflow.execution_mode,
        execution_result=workflow.execution_result,
        approved_at=workflow.approved_at,
        executed_at=workflow.executed_at,
        created_at=workflow.created_at,
        execution=view(db,workflow.id) if db is not None else None,
    )


def _apply_action_metadata(workflow: ActionWorkflow, descriptor: dict, proposed_action: dict) -> None:
    enriched = annotate_restart_action(descriptor, proposed_action)
    enriched = normalize_action(enriched, descriptor=descriptor)
    if enriched.get('type') == 'run_redis_command':
        import hashlib
        services = [item for item in descriptor.get('services', []) if item.get('name') == enriched.get('service')]
        if len(services) == 1:
            from app.core.security import decrypt_sensitive_fields
            config = decrypt_sensitive_fields(services[0].get('config') or {})
            enriched['execution_policy'] = {**enriched.get('execution_policy', {}),
                'target_binding': hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()}
    workflow.proposed_action = enriched
    workflow.target_service = str(enriched.get("service", "") or "")
    workflow.target_resource = str(enriched.get("target_resource", "") or "")
    workflow.execution_mode = str(enriched.get("execution_mode", "") or "")
    if enriched.get('type') in ('restart_container','restart_systemd') and enriched.get('restart_ready'):
        from datetime import timedelta
        from app.services.workflows.conversation import binding, APPROVAL_SECONDS
        policy=dict(enriched.get('execution_policy') or {})
        policy.setdefault('binding',binding(descriptor,enriched))
        policy.setdefault('expires_at',(datetime.now(timezone.utc)+timedelta(seconds=APPROVAL_SECONDS)).isoformat())
        workflow.proposed_action={**enriched,'execution_policy':policy}


def _workflow_question(question: str, context: dict) -> str:
    if context.get("analysis_type") != "stuck_tasks":
        return question
    raw_worker_health = context.get("worker_health", [])
    if not isinstance(raw_worker_health, list):
        raw_worker_health = []
    worker_health = [
        {
            "name": str(item.get("name", ""))[:100],
            "ok": bool(item.get("ok")),
            "detail": str(item.get("detail", ""))[:300],
        }
        for item in raw_worker_health[:20]
        if isinstance(item, dict) and item.get("name")
    ]
    safe_context = {
        "analysis_type": "stuck_tasks",
        "stuck_count": _bounded_int(context.get("stuck_count"), default=0, lower=0, upper=1000000000),
        "stuck_threshold_minutes": _bounded_int(
            context.get("stuck_threshold_minutes"),
            default=30,
            lower=1,
            upper=10080,
        ),
        "worker_health": worker_health,
    }
    return (
        f"{question}\n\n"
        "平台刚完成只读任务卡住分析，以下是已验证的结构化证据。"
        "请优先基于证据提出操作；不要修改业务任务数据。若 Worker 异常，可建议检查或重启对应服务，仍需审批。\n"
        f"{json.dumps(safe_context, ensure_ascii=False)}"
    )


def _bounded_int(value, *, default: int, lower: int, upper: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(lower, min(parsed, upper))


async def create_workflow(
    session: Session,
    system_id: int,
    org_id: int,
    body: WorkflowStart,
    current_user: User,
) -> WorkflowOut:
    system = require_system(session, system_id, org_id)
    descriptor = system_to_descriptor(system, list_enabled_services_for_system(session, system_id))

    workflow = ActionWorkflow(
        org_id=org_id,
        system_id=system_id,
        requested_by_user_id=current_user.id,
        thread_id="",
        question=body.question,
    )
    session.add(workflow)
    session.commit()
    session.refresh(workflow)

    try:
        thread_id, diagnosis, proposed_action = await start_workflow(
            system_id=system_id,
            org_id=org_id,
            question=_workflow_question(body.question, body.context),
            descriptor=descriptor,
        )
    except Exception as exc:
        workflow.status = "error"
        workflow.execution_result = str(exc)
        workflow.updated_at = datetime.now(timezone.utc)
        session.add(workflow)
        session.commit()
        raise RuntimeError(f"AI 分析失败: {exc}") from exc

    workflow.thread_id = thread_id
    workflow.diagnosis = diagnosis
    _apply_action_metadata(workflow, descriptor, proposed_action)
    workflow.updated_at = datetime.now(timezone.utc)
    session.add(workflow)
    record_audit_event(
        session,
        org_id=org_id,
        system_id=system_id,
        actor_type="user",
        actor_id=str(current_user.id),
        event_type="workflow.created",
        target_type="workflow",
        target_id=str(workflow.id),
        status="success",
        input={
            "question": body.question,
            "analysis_type": body.context.get("analysis_type", ""),
            "stuck_count": body.context.get("stuck_count"),
        },
        output={"diagnosis": workflow.diagnosis, "proposed_action": workflow.proposed_action},
    )
    session.commit()
    session.refresh(workflow)
    return to_workflow_out(workflow, system_name=system.name)


def _workflow_outputs(session: Session, workflows: list[ActionWorkflow]) -> list[WorkflowOut]:
    names = _system_names(session, {item.system_id for item in workflows})
    return [
        to_workflow_out(item, system_name=names.get(item.system_id, f"系统 #{item.system_id}"))
        for item in workflows
    ]


def list_workflows(session: Session, system_id: int, org_id: int) -> list[WorkflowOut]:
    require_system(session, system_id, org_id)
    rows = list_workflows_for_system(session, system_id)
    return _workflow_outputs(session, rows)


def list_org_workflows(
    session: Session,
    org_id: int,
    *,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> WorkflowPageOut:
    limit = max(1, min(limit, 100))
    offset = max(0, offset)
    rows = list_workflows_for_org(session, org_id, status=status, limit=limit, offset=offset)
    total = count_workflows_for_org(session, org_id, status=status)
    return WorkflowPageOut(
        items=_workflow_outputs(session, rows),
        total=total,
        offset=offset,
        limit=limit,
    )


def list_pending_workflows(
    session: Session,
    org_id: int,
    limit: int = 50,
    offset: int = 0,
) -> WorkflowPageOut:
    return list_org_workflows(session, org_id, status="pending", limit=limit, offset=offset)


def get_action_catalog() -> list[dict]:
    return list_action_catalog()


def get_workflow(session: Session, system_id: int, workflow_id: int, org_id: int) -> WorkflowOut:
    workflow = get_workflow_for_org(session, workflow_id, system_id, org_id)
    if not workflow:
        raise LookupError("工作流不存在")
    system = session.get(MonitoredSystem, system_id)
    return to_workflow_out(workflow, system_name=system.name if system else "")


async def decide_workflow(
    session: Session, system_id: int, workflow_id: int, org_id: int,
    body: WorkflowDecision, current_user: User | None,
) -> WorkflowOut:
    """The DB claim owns execution authority; HTTP retries never resend writes."""
    import asyncio
    from sqlalchemy import update
    from datetime import timedelta
    from app.services.workflows.conversation import (
        APPROVAL_SECONDS, EXECUTION_SECONDS, binding, stamp, recover_stale_execution,
    )
    from app.services.workflows.confirmation import password_check, confirm, permits, ACTIONS
    if current_user is not None and body.proof:
        raise PermissionError('OPS 入口不接受外部确认凭据')
    if current_user is None and (not body.approved or not body.proof):
        raise PermissionError('缺少外部单次操作确认')
    if current_user is not None:
        preflight = get_workflow_for_org(session, workflow_id, system_id, org_id)
        if not preflight:
            raise LookupError('工作流不存在')
        preliminary_system = require_system(session, system_id, org_id)
        may_cancel = not body.approved and (current_user.role == 'owner' or preflight.requested_by_user_id == current_user.id)
        if not may_cancel and not permits(preliminary_system, current_user, preflight.proposed_action):
            raise PermissionError('未获得该目标及操作的明确授权')
        if body.approved:
            password_check(session, current_user, body.password)
    # Serialize approval claims for the same system as well as each workflow.
    # This prevents two different proposals restarting the same target together.
    from app.services.diagnostics.chats import lock_system
    lock_system(session, system_id, org_id)
    workflow = get_workflow_for_org(session, workflow_id, system_id, org_id)
    if not workflow:
        raise LookupError("工作流不存在")
    system = require_system(session, system_id, org_id)
    # The service enforces roles too, so direct callers cannot bypass the route.
    if current_user is not None and current_user.org_id != org_id:
        raise PermissionError("当前账号无权操作此系统")
    action = dict(workflow.proposed_action or {})
    restart = action.get("type") in ("restart_container", "restart_systemd")
    may_cancel = current_user is not None and not body.approved and (current_user.role == 'owner' or workflow.requested_by_user_id == current_user.id)
    if current_user is not None and not may_cancel and not permits(system, current_user, action):
        raise PermissionError("未获得该目标及操作的明确授权")
    if body.approved and current_user is not None and action.get('type') in ACTIONS:
        from app.services.workflows.confirmation import binding as confirmation_binding
        if body.binding != confirmation_binding(workflow):
            raise ValueError('操作目标或参数已变化，请重新打开确认框')
    recover_stale_execution(session, workflow)
    if workflow.status != 'pending' and current_user is not None:
        return to_workflow_out(workflow, system_name=system.name)
    confirmation = await confirm(session, workflow, system, current_user, proof=body.proof) if body.approved and action.get('type') in ACTIONS else None
    if workflow.status != "pending":
        # Return the existing decision/result, including execution unknown. No
        # graph resume and no command dispatch on a replay.
        return to_workflow_out(workflow, system_name=system.name)
    now = datetime.now(timezone.utc)
    policy = dict(action.get("execution_policy") or {})
    expires = stamp(policy.get("expires_at")) or (stamp(workflow.created_at) + timedelta(seconds=APPROVAL_SECONDS))
    state, result = ("approved", "等待执行方确认") if body.approved else ("rejected", body.reason or "用户拒绝")
    descriptor = system_to_descriptor(system, list_enabled_services_for_system(session, system_id))
    if body.approved:
        if restart and action.get('restart_ready') is False:
            raise PermissionError(action.get('restart_blocker') or '此目标不允许控制')
        if action.get('type') == 'run_redis_command':
            from app.services.workflows.confirmation import validate_redis_target
            validate_redis_target(session, workflow, system)
        if now >= expires:
            state, result = "expired", "审批申请已超过15分钟，请重新提交，不会执行。"
        elif restart:
            try:
                current_binding = binding(descriptor, action)
                if policy.get("binding") and current_binding != policy["binding"]:
                    raise RuntimeError("服务注册配置已变更")
            except RuntimeError as exc:
                state, result = "invalidated", f"{exc}；请重新生成提案，不会执行。"
    if state == "approved" and restart:
        active = session.exec(select(ActionWorkflow).where(ActionWorkflow.org_id == org_id,
            ActionWorkflow.system_id == system_id, ActionWorkflow.id != workflow_id,
            ActionWorkflow.status == "approved", ActionWorkflow.target_service == workflow.target_service)).first()
        if active is not None:
            recover_stale_execution(session, active)
            if active.status == "approved":
                raise ValueError("该服务已有操作正在执行，请等待其结果后再审批")
    if state == "approved":
        policy["execution_deadline"] = (now + timedelta(seconds=EXECUTION_SECONDS)).isoformat()
        action["execution_policy"] = policy
    values = {"status": state, "execution_result": result, "updated_at": now}
    if state == "approved":
        values.update(approved_by_user_id=current_user.id if current_user else None, approved_at=now, proposed_action=action)
    changed = session.execute(update(ActionWorkflow).where(ActionWorkflow.id == workflow.id,
        ActionWorkflow.org_id == org_id, ActionWorkflow.system_id == system_id,
        ActionWorkflow.status == "pending").values(**values)).rowcount
    if changed != 1:
        session.rollback()
        session.refresh(workflow)
        return to_workflow_out(workflow, system_name=system.name)
    execution_id=None
    if state=='approved' and restart:
        from app.services.workflows.reliable import prepare
        execution_id=prepare(session,workflow,descriptor)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type="user",
        actor_id=str(current_user.id) if current_user else "svom:" + confirmation.actor_id, event_type=f"workflow.{state}", target_type="workflow",
        target_id=str(workflow.id), status=state, input={"approved": body.approved},
        output={"service": workflow.target_service, "reason": result})
    session.commit()
    session.refresh(workflow)
    if state != "approved":
        return to_workflow_out(workflow, system_name=system.name)

    if restart:
        async def reliable_execution():
            from app.services.workflows.reliable import dispatch,verify,TERMINAL
            from app.models.restart_executions import RestartExecution
            from app.core.database import engine
            try:
                await dispatch(execution_id)
                for _ in range(100):
                    with Session(engine) as db:
                        row=db.get(RestartExecution,execution_id)
                        phase=row.phase
                    if phase in ('succeeded','verifying'):
                        await verify(execution_id)
                        break
                    if phase in TERMINAL or phase in ('unknown','queued'):break
                    await asyncio.sleep(.5)
            except Exception:
                pass # durable sending/unknown state is reconciled without replay
        task=asyncio.create_task(reliable_execution())
        _executions.add(task);task.add_done_callback(_executions.discard)
        await asyncio.shield(task)
        session.refresh(workflow)
        return to_workflow_out(workflow,system_name=system.name)

    async def execute():
        try:
            from app.services.workflows.confirmation import validate_dispatch
            if action.get('type') in ACTIONS:
                await validate_dispatch(session, workflow, system)
            if policy.get("prepared"):
                from app.agent.workflows.runner import execute_prepared_workflow
                await asyncio.wait_for(execute_prepared_workflow(
                    thread_id=workflow.thread_id, system_id=system_id, org_id=org_id,
                    question=workflow.question, diagnosis=workflow.diagnosis,
                    descriptor=descriptor, action=action), timeout=EXECUTION_SECONDS)
            else:
                await asyncio.wait_for(resume_workflow(workflow.thread_id), timeout=EXECUTION_SECONDS)
        except BaseException as exc:
            # A timeout/disconnection does not prove that the restart failed.
            # Use a fresh session: the HTTP connection may already be gone.
            from app.core.database import engine
            with Session(engine) as db:
                db.execute(update(ActionWorkflow).where(ActionWorkflow.id == workflow_id,
                    ActionWorkflow.status == "approved").values(status="unknown",
                    execution_result="执行结果未确认，操作可能已经发生，请人工核实；不会自动重试。",
                    updated_at=datetime.now(timezone.utc)))
                db.commit()
            if isinstance(exc, asyncio.CancelledError):
                raise
        finally:
            from app.core.database import engine
            with Session(engine) as db:
                row = db.get(ActionWorkflow, workflow_id)
                record_audit_event(db, org_id=org_id, system_id=system_id,
                    actor_type="platform", actor_id="workflow", event_type="workflow.executed",
                    target_type="workflow", target_id=str(workflow_id),
                    status=row.status if row else "unknown", input={},
                    output={"execution_result": row.execution_result if row else "unknown"}, commit=True)

    task = asyncio.create_task(execute())
    _executions.add(task)
    task.add_done_callback(_executions.discard)
    # A caller disconnect does not cancel the approved execution task.
    await asyncio.shield(task)
    session.refresh(workflow)
    return to_workflow_out(workflow, system_name=system.name)


# Keep approved tasks alive even if the originating request disconnects. A
# process crash is intentionally not recovered by re-executing the command.
_executions = set()
