"""Turn explicit user intent into a bounded proposal, never into execution authority.

No model output, retrieved document, external actor string or prior answer may
approve an operation. Generic repair requests only ask for the intended action.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlmodel import Session, select

from app.models.diagnostics import DiagnosisReport
from app.models.workflows import ActionWorkflow
from app.services.audit import record_audit_event
from app.services.descriptors.builder import system_to_descriptor
from app.repositories.systems import list_enabled_services_for_system
from app.services.systems.restart import get_service_runtime, resolve_registered_restart_target

APPROVAL_SECONDS = 15 * 60
EXECUTION_SECONDS = 120
# Full matches deliberately exclude hypothetical questions, negation, logs and
# multi-operation instructions. Recognition is proposal creation only.
_RESTART = re.compile(r'^(?:请|麻烦)?(?:帮我|帮忙)?(?:申请|执行)?重启(?:一下)?\s*(.{1,100}?)(?:一下|吧)?[。！!]?$', re.I)
_FIX_TARGET = re.compile(r'^(?:请|麻烦)?(?:帮我|帮忙)?(?:修复|修好|处理)\s*(.{1,100}?)(?:一下|吧)?[。！!]?$', re.I)
_GENERIC = re.compile(r'^(?:请|麻烦)?(?:帮我|帮忙)?(?:修复|修好|解决|处理)(?:一下)?(?:刚才的|上面的|这个|该|这|它)?(?:问题|故障|异常)?(?:一下|吧)?[。！!]?$', re.I)


def repair_intent(question: str) -> tuple[str, str] | None:
    text = (question or '').strip()
    if re.search(r'[\n\r?？;；`<>]|不要|别重启|能不能|能否|是否|怎么|如何|如果|假如|然后|并且|以及', text):
        return None
    match = _RESTART.fullmatch(text)
    if match:
        target = match[1].strip()
        if re.search(r'和|与|、|及|所有|全部', target):
            return ('clarify', '')
        return ('restart', target)
    if _GENERIC.fullmatch(text):
        return ('clarify', '')
    fix = _FIX_TARGET.fullmatch(text)
    return ('clarify', fix[1].strip()) if fix else None


def stamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result
    except (TypeError, ValueError):
        return None


def binding(descriptor: dict, action: dict) -> str:
    """Bind only the selected service's execution and verification config.

    Hashes can contain credentials but never expose their preimage on cards.
    Other services changing must not invalidate an unrelated proposal.
    """
    target = resolve_registered_restart_target(descriptor, action)
    service = next(s for s in descriptor['services'] if s['name'] == target['service'])
    payload = {'local': bool(descriptor.get('local')), 'service': service, 'target': target}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def recover_stale_execution(session: Session, workflow: ActionWorkflow):
    """Fail closed after loss of an executor. Reading never resends an action."""
    from sqlalchemy import update
    from app.models.restart_executions import RestartExecution
    if session.exec(select(RestartExecution.id).where(RestartExecution.workflow_id==workflow.id)).first():
        return # durable executor reconciles its own states, never infer from old deadline
    policy = (workflow.proposed_action or {}).get('execution_policy') or {}
    deadline = stamp(policy.get('execution_deadline'))
    expires = stamp(policy.get('expires_at'))
    if workflow.status == 'pending' and expires and datetime.now(timezone.utc) >= expires:
        session.execute(update(ActionWorkflow).where(ActionWorkflow.id == workflow.id,
            ActionWorkflow.status == 'pending').values(status='expired',
            execution_result='审批申请已超过15分钟，请重新提交，不会执行。', updated_at=datetime.now(timezone.utc)))
        session.commit()
        session.refresh(workflow)
    if workflow.status == 'approved' and deadline and datetime.now(timezone.utc) > deadline:
        session.execute(update(ActionWorkflow).where(ActionWorkflow.id == workflow.id,
            ActionWorkflow.status == 'approved').values(status='unknown',
            execution_result='执行方未在期限内确认结果，操作可能已经发生。请人工核实，不会自动重试。',
            updated_at=datetime.now(timezone.utc)))
        session.commit()
        session.refresh(workflow)


def workflow_view(session: Session, workflow: ActionWorkflow) -> dict:
    # No descriptor/credential fields leave the backend.
    recover_stale_execution(session, workflow)
    from app.services.workflows.service import to_workflow_out
    return to_workflow_out(workflow).model_dump(mode='json')


def _named(services, target):
    normalized = re.sub(r'\s+', '', target).casefold()
    normalized = re.sub(r'(?:数据库|服务|容器)$', '', normalized)
    matches = []
    for service in services:
        name = re.sub(r'\s+', '', service.name).casefold()
        # Whole identifier/word matching avoids mysql matching mysql-backup or
        # arbitrary substrings. Ambiguous deployments always ask the user.
        aliases = {name, re.sub(r'(?:数据库|服务|容器)$', '', name)}
        if normalized in aliases or (normalized and re.search(r'(?<![a-z0-9])' + re.escape(normalized) + r'(?![a-z0-9])', name)):
            matches.append(service)
    return matches


def prepare_repair(session: Session, system, question: str, *, actor_id='', chat_id='',
                   follow_up_report_id=None, submission_id=None, external_request_id=''):
    intent = repair_intent(question)
    if not intent:
        return None
    from app.services.diagnostics.chats import attach_chat, lock_system
    from app.services.diagnostics.reports import save_diagnosis_report
    from app.services.diagnostics.responses import build_diagnose_response
    from app.services.workflows.service import _apply_action_metadata
    lock_system(session, system.id, system.org_id)
    if chat_id:
        attach_chat(session, system.id, system.org_id, chat_id, question)
    kind, target = intent
    services = list_enabled_services_for_system(session, system.id)
    from app.core.shared_path import ensure_shared_path
    ensure_shared_path()
    from operation_boundaries import assert_business_target
    protected = []
    for service in services:
        runtime = get_service_runtime(service)
        try:
            if runtime['container']: assert_business_target('container', runtime['container'], platform_host=system.local)
            if runtime['systemd_unit']: assert_business_target('systemd', runtime['systemd_unit'], platform_host=system.local)
        except PermissionError:
            protected.append(service)
    if _named(protected, target): kind = 'protected'
    services = [service for service in services if service not in protected]
    descriptor = system_to_descriptor(system, services)
    source = session.get(DiagnosisReport, follow_up_report_id) if follow_up_report_id else None
    if source and (source.org_id != system.org_id or source.system_id != system.id or not chat_id or
                   (source.business_context or {}).get('chat_id') != chat_id):
        # Do not expose even existence/content of an out-of-scope source.
        raise LookupError('关联诊断不属于当前对话')
    if target in ('它', '这个服务', '该服务', '刚才那个', '刚才的服务') or (kind == 'clarify' and not target):
        # Resolve a pronoun only from an explicitly named prior question. Prior
        # model prose is not an authoritative resource selector.
        fresh_source = bool(source and source.status == 'success' and stamp(source.created_at) and
            timedelta(0) <= datetime.now(timezone.utc) - stamp(source.created_at) <= timedelta(minutes=15))
        candidates = _named(services, source.question) if fresh_source else []
        if fresh_source and not candidates:
            # Use explicit identifiers in the user's prior question, never model claims.
            candidates = [s for s in services if re.search(r'(?<![a-zA-Z0-9])' + re.escape(s.name) + r'(?![a-zA-Z0-9])', source.question, re.I)]
    else:
        candidates = _named(services, target) if target else []
    context = {'chat_id': chat_id, 'repair_request': {'version': 1,
        'source_report_id': source.id if source else None, 'kind': 'clarification'},
        'interaction': {'requested': 'auto', 'resolved': 'repair', 'reason': 'explicit_user_request', 'version': 1}}
    workflow = None
    answer = '你希望执行什么操作、针对哪个服务？目前支持申请重启已登记的 Docker／systemd 服务。'
    options = candidates or services
    context['repair_request']['options'] = [s.name for s in options if any(get_service_runtime(s).get(k) for k in ('container', 'systemd_unit'))][:12]
    if kind == 'protected':
        answer = '该服务属于运维平台自身依赖，只允许只读监控，Agent 不能控制；请由平台维护人员处理。'
        context['repair_request'].update(kind='blocked', options=[])
    if kind == 'restart' and len(candidates) != 1:
        answer = ('匹配到多个实例，请选择要重启的具体服务。' if candidates else
                  f'没有找到唯一对应的已登记服务“{target}”，请确认具体服务名称。')
    if kind == 'clarify' and len(candidates) == 1:
        answer = f'你希望对“{candidates[0].name}”执行什么修复操作？如果要申请重启，可选择下方按钮；重启不保证修复根因。'
        if not context['repair_request']['options']:
            answer = f'你希望对“{candidates[0].name}”执行什么修复操作？该服务尚未登记重启目标；若需要重启，请管理员在 OPS 的系统配置 → 已注册服务 → 重启配置中登记。'
    if kind == 'restart' and len(candidates) == 1:
        selected = candidates[0]
        runtime = get_service_runtime(selected)
        action_type = 'restart_container' if runtime['container'] else 'restart_systemd'
        args = {'container': runtime['container']} if runtime['container'] else {'unit': runtime['systemd_unit']}
        if not any(args.values()):
            answer = f'服务“{selected.name}”尚未登记重启目标，当前不能自动重启。请管理员在 OPS 的系统配置 → 已注册服务 → 重启配置中登记 Docker 容器或 systemd 服务。'
        else:
            now = datetime.now(timezone.utc)
            action = {'type': action_type, 'service': selected.name, 'args': args,
                'description': f'重启服务“{selected.name}”',
                'impact': '会中断现有连接和进行中的请求；数据库重启还可能中断事务并触发恢复。重启不能保证修复根因。',
                'rollback': '重启无法撤销；失败时人工核实服务、依赖和数据状态，不自动重复执行。',
                'verification': '重启后检查已登记的服务探活；探活通过不代表全部业务恢复。',
                'source_report_id': source.id if source else None,
                'chat_id': chat_id, 'requested_actor': actor_id,
                'execution_policy': {'version': 1, 'prepared': True,
                    'expires_at': (now + timedelta(seconds=APPROVAL_SECONDS)).isoformat()}}
            action['execution_policy']['binding'] = binding(descriptor, action)
            rows = session.exec(select(ActionWorkflow).where(ActionWorkflow.org_id == system.org_id,
                ActionWorkflow.system_id == system.id, ActionWorkflow.status.in_(['pending', 'approved']))).all()
            # The system row lock serializes this check+insert across API workers.
            for row in rows:
                old = row.proposed_action or {}
                policy = old.get('execution_policy') or {}
                if (old.get('chat_id') == chat_id and old.get('requested_actor') == actor_id and
                    policy.get('binding') == action['execution_policy']['binding'] and
                    ((row.status == 'pending' and stamp(policy.get('expires_at')) and stamp(policy['expires_at']) > now) or
                     (row.status == 'approved' and stamp(policy.get('execution_deadline')) and stamp(policy['execution_deadline']) > now))):
                    workflow = row
                    break
            if workflow is None:
                user_id = int(actor_id) if str(actor_id).isdigit() else None
                workflow = ActionWorkflow(org_id=system.org_id, system_id=system.id,
                    requested_by_user_id=user_id, thread_id=uuid4().hex, question=question,
                    diagnosis='根据你的明确操作请求创建提案，不代表已确认故障根因。')
                _apply_action_metadata(workflow, descriptor, action)
                session.add(workflow)
                session.flush()
                record_audit_event(session, org_id=system.org_id, system_id=system.id,
                    actor_type='user' if user_id else 'openapi', actor_id=actor_id,
                    event_type='workflow.created', target_type='workflow', target_id=str(workflow.id),
                    status='pending', input={'source_report_id': source.id if source else None},
                    output={'service': selected.name, 'action': action_type})
            context['repair_request'].update(kind='proposal', workflow_id=workflow.id, options=[])
            answer = ('该服务的重启申请正在执行，请等待并刷新结果，不会重复下发。' if workflow.status == 'approved' else
                      f'已创建重启“{selected.name}”的申请，请在下方核对目标并输入本站登录密码确认。执行需要对应操作授权。')
    report = save_diagnosis_report(session, org_id=system.org_id, system_id=system.id,
        user_id=int(actor_id) if str(actor_id).isdigit() else None, report_type='repair_request',
        question=question, answer=answer, external_request_id=external_request_id,
        business_context=context, commit=False)
    if submission_id:
        from app.models.submissions import DiagnosisSubmission
        submission = session.get(DiagnosisSubmission, submission_id)
        if not submission or submission.report_id is not None:
            raise ValueError('提交身份已失效')
        submission.report_id = report.id
        session.add(submission)
    session.commit()
    if workflow:
        context['repair_request']['workflow'] = workflow_view(session, workflow)
    return build_diagnose_response(report_id=report.id, system_id=system.id, status='success',
        answer=answer, business_context=context)
