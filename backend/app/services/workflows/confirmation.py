"""Per-operation reauthentication and source-scoped grants.

The external system token is only a transport identity. It cannot confirm an
operation without a distinct signed assertion and a live authorization check.
"""
import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import httpx
from fastapi import HTTPException
from sqlmodel import select
from app.core.config import settings
from app.core.security import verify_password
from app.models.auth import User
from app.models.operation_confirmations import OperationConfirmation, OperationPasswordGuard
from app.services.workflows.actions import ACTION_CATALOG

ACTIONS = {key for key, value in ACTION_CATALOG.items() if value.approval_required}


def policy(system):
    return (system.restart_policy or {}).get('operation_grants', [])


def permits(system, user, action):
    if not user or user.org_id != system.org_id:
        return False
    if action.get('type') in ('health_check', 'fetch_logs', 'manual'):
        return True
    from app.core.shared_path import ensure_shared_path
    ensure_shared_path()
    from operation_boundaries import assert_business_target
    try:
        args = action.get('args') or {}
        if action.get('type') == 'restart_container': assert_business_target('container', args.get('container') or action.get('target_resource', ''), platform_host=system.local)
        if action.get('type') == 'restart_systemd': assert_business_target('systemd', args.get('unit') or action.get('target_resource', ''), platform_host=system.local)
    except PermissionError:
        return False
    return any(str(g.get('user_id')) == str(user.id) and g.get('action_type') == action.get('type')
        and g.get('service') in ('*', action.get('service'))
        and g.get('resource') in ('*', action.get('target_resource') or action.get('service'))
        for g in policy(system))


def binding(workflow):
    # Bind the entire action, including Redis command parameters and target config.
    action = json.loads(json.dumps(workflow.proposed_action))
    action.get('execution_policy', {}).pop('execution_deadline', None)
    raw = json.dumps({'id': workflow.id, 'system': workflow.system_id,
        'action': action, 'resource': workflow.target_resource},
        sort_keys=True, separators=(',', ':'), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def challenge(workflow, system):
    return {'workflow_id': workflow.id, 'system_id': system.id, 'system_code': system.key,
        'binding': binding(workflow), 'action_type': workflow.proposed_action.get('type'),
        'action_label': ACTION_CATALOG.get(workflow.proposed_action.get('type'), ACTION_CATALOG['manual']).label,
        'service': workflow.target_service, 'resource': workflow.target_resource or workflow.target_service,
        'impact': workflow.proposed_action.get('impact', ''), 'parameters': {k:v for k,v in workflow.proposed_action.get('args',{}).items() if k in ('container','unit','command')}, 'status': workflow.status}


def password_check(db, user, password):
    # Serialize by account across API processes. Guards survive restarts.
    user = db.exec(select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True)).one()
    guard = db.get(OperationPasswordGuard, user.id)
    now = datetime.now(timezone.utc)
    if guard is None:
        guard = OperationPasswordGuard(user_id=user.id, window_start=now)
    start = guard.window_start.replace(tzinfo=timezone.utc) if guard.window_start.tzinfo is None else guard.window_start
    if (now - start).total_seconds() >= 600:
        guard.failures = 0
        guard.window_start = now
    if guard.failures >= 5:
        raise HTTPException(429, '密码确认失败次数过多，请在10分钟窗口结束后再试')
    try:
        valid = bool(password) and verify_password(password, user.hashed_password)
    except (ValueError, TypeError):
        valid = False
    guard.failures = 0 if valid else guard.failures + 1
    db.add(guard)
    db.commit()  # Failure count must survive the rejected request's rollback.
    if not valid:
        raise HTTPException(403, '密码错误，未执行操作')


def issuer(system):
    try:
        config = json.loads(settings.operation_issuers).get(system.key, {})
        if len(config.get('secret', '')) < 32 or not config.get('verify_url'):
            raise ValueError()
        return config
    except Exception:
        raise PermissionError('该系统尚未配置可信的操作确认通道') from None


def sign(claims, secret):
    payload = base64.urlsafe_b64encode(json.dumps(claims, separators=(',', ':'), ensure_ascii=False).encode()).rstrip(b'=').decode()
    return payload + '.' + hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def decode(proof, secret):
    try:
        if len(proof) > 12000:
            raise ValueError()
        payload, signature = proof.split('.')
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise ValueError()
        claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        now = time.time()
        if not now < float(claims['exp']) <= now + 125 or float(claims['iat']) > now + 5:
            raise ValueError()
        return claims
    except Exception:
        raise PermissionError('操作确认凭据无效或已过期') from None


async def remote_valid(system, confirmation):
    config = issuer(system)
    # Caller cannot supply a callback URL. Destinations are deployment-controlled.
    claims = {**confirmation.claims, 'purpose': 'verify', 'confirmation_nonce': confirmation.id, 'nonce': uuid4().hex,
        'iat': int(time.time()), 'exp': int(time.time()) + 15}
    try:
        async with httpx.AsyncClient(timeout=4, trust_env=False, follow_redirects=False) as client:
            response = await client.post(config['verify_url'], json={'proof': sign(claims, config['secret'])})
            response.raise_for_status()
            result = response.json()
        if result.get('allowed') is not True:
            raise ValueError()
    except Exception:
        raise PermissionError('无法确认 SVOM 当前操作授权，未执行；请检查授权及验证通道') from None


async def confirm(db, workflow, system, user, password='', proof=''):
    expected = binding(workflow)
    previous = db.exec(select(OperationConfirmation).where(OperationConfirmation.workflow_id == workflow.id)).first()
    if proof:
        claims = decode(proof, issuer(system)['secret'])
        if (claims.get('purpose') != 'confirm' or claims.get('system_code') != system.key
            or claims.get('workflow_id') != workflow.id or claims.get('binding') != expected
            or not isinstance(claims.get('actor_id'), str) or not claims['actor_id']
            or not isinstance(claims.get('nonce'), str) or len(claims['nonce']) != 32):
            raise PermissionError('操作确认与当前用户、系统或目标不匹配')
        if previous:
            if previous.source != 'svom' or previous.id != claims['nonce'] or previous.actor_id != claims['actor_id']:
                raise PermissionError('操作已由其他确认处理，请刷新状态')
            return previous
        confirmation = OperationConfirmation(id=claims['nonce'], workflow_id=workflow.id,
            org_id=system.org_id, system_id=system.id, source='svom', actor_id=claims['actor_id'],
            binding=expected, claims=claims, expires_at=datetime.fromtimestamp(claims['exp'], timezone.utc))
        await remote_valid(system, confirmation)
    else:
        if not user or user.org_id != system.org_id:
            raise PermissionError('身份与操作系统不匹配')
        if not permits(system, user, workflow.proposed_action):
            raise PermissionError('未获得该系统、目标及操作的明确授权')
        # Performed by the API before acquiring operation locks; service also
        # requires password, so direct internal callers cannot bypass the gate.
        if previous:
            if previous.source != 'ops' or previous.actor_id != str(user.id):
                raise PermissionError('操作已由其他用户确认')
            return previous
        confirmation = OperationConfirmation(id=uuid4().hex, workflow_id=workflow.id,
            org_id=system.org_id, system_id=system.id, source='ops', actor_id=str(user.id),
            binding=expected, expires_at=datetime.now(timezone.utc) + timedelta(seconds=120))
    if workflow.status != 'pending':
        raise PermissionError('旧操作缺少密码确认记录；未发送的操作须重新确认，已发送的操作仅回查')
    db.add(confirmation)
    db.flush()
    return confirmation


async def validate_dispatch(db, workflow, system):
    confirmation = db.exec(select(OperationConfirmation).where(OperationConfirmation.workflow_id == workflow.id)).first()
    if not confirmation:
        raise PermissionError('缺少密码确认记录，不能派发')
    expires = confirmation.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) >= expires:
        raise PermissionError('操作确认已过期')
    if confirmation.binding != binding(workflow):
        raise PermissionError('操作参数已变化，请重新生成申请')
    # execution_deadline is assigned after confirmation; bind the original action
    # independently from that dispatch bookkeeping field.
    validate_redis_target(db, workflow, system)
    if confirmation.source == 'ops':
        user = db.get(User, int(confirmation.actor_id))
        if not permits(system, user, workflow.proposed_action):
            raise PermissionError('操作授权已撤销')
    else:
        await remote_valid(system, confirmation)
    return confirmation


def migrate_explicit_grants(db):
    from app.models.systems import MonitoredSystem
    for system in db.exec(select(MonitoredSystem)).all():
        old = dict(system.restart_policy or {})
        if old.get('operation_grants_version') == 1:
            continue
        grants = []
        for uid in old.get('authorized_user_ids', []):
            user = db.get(User, int(uid)) if str(uid).isdigit() else None
            if user and user.org_id == system.org_id and user.role != 'owner':
                grants.extend({'user_id': user.id, 'service': '*', 'resource': '*', 'action_type': action}
                    for action in ('restart_container', 'restart_systemd'))
        old.update(operation_grants=grants, operation_grants_version=1)
        system.restart_policy = old
        db.add(system)
    db.commit()


def migrate_unsent_confirmations(db):
    """Only positively never-sent legacy records may return to confirmation."""
    from app.models.workflows import ActionWorkflow
    from app.models.restart_executions import RestartExecution
    for row in db.exec(select(RestartExecution).where(RestartExecution.phase == 'queued', RestartExecution.sent_at.is_(None))).all():
        confirmation = db.exec(select(OperationConfirmation).where(OperationConfirmation.workflow_id == row.workflow_id)).first()
        workflow = db.get(ActionWorkflow, row.workflow_id)
        if confirmation or not workflow or workflow.status != 'approved':
            continue
        db.delete(row)
        workflow.status = 'pending'
        workflow.approved_by_user_id = None
        workflow.approved_at = None
        workflow.execution_result = '升级后需输入本站登录密码重新确认；原操作尚未发送。'
        action = dict(workflow.proposed_action or {})
        action['execution_policy'] = dict(action.get('execution_policy') or {})
        action['execution_policy'].pop('execution_deadline', None)
        workflow.proposed_action = action
        db.add(workflow)
    db.commit()


def validate_redis_target(db, workflow, system):
    if workflow.proposed_action.get('type') != 'run_redis_command':
        return
    raise PermissionError('运维平台本机 Redis 不允许 Agent 写操作；可继续只读查询')
