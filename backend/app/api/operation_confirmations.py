"""Password confirmations and explicit OPS grants. No model participates."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlmodel import Session, select
from app.core.database import get_session
from app.core.deps import get_current_user
from app.models.auth import User
from app.models.systems import Service
from app.models.workflows import ActionWorkflow
from app.services.systems.service import require_system
from app.services.workflows.confirmation import ACTIONS, challenge, policy
from app.services.audit import record_audit_event

router = APIRouter(prefix='/systems', tags=['operation-confirmations'])


class Grant(BaseModel):
    user_id: int
    service: str = Field(min_length=1, max_length=200)
    resource: str = Field(min_length=1, max_length=300)
    action_type: str


class Grants(BaseModel):
    grants: list[Grant] = Field(max_length=500)


@router.get('/{system_id}/operation-grants')
def get_grants(system_id: int, db: Session = Depends(get_session), user: User = Depends(get_current_user)):
    system = require_system(db, system_id, user.org_id)
    grants = policy(system)
    return {'grants': grants if user.role == 'owner' else [g for g in grants if g['user_id'] == user.id],
        'can_manage': user.role == 'owner', 'actions': sorted(ACTIONS),
        'services': [{'service': s.name, 'resource': s.config.get('container') or s.config.get('systemd_unit') or s.name}
            for s in db.exec(select(Service).where(Service.system_id == system.id, Service.enabled == True)).all()]}


@router.put('/{system_id}/operation-grants')
def set_grants(system_id: int, body: Grants, db: Session = Depends(get_session), user: User = Depends(get_current_user)):
    system = require_system(db, system_id, user.org_id)
    if user.role != 'owner':
        raise HTTPException(403, '仅组织管理员可管理授权；管理资格不代表执行权限')
    services = {s.name: s for s in db.exec(select(Service).where(Service.system_id == system_id, Service.enabled == True)).all()}
    for grant in body.grants:
        member = db.get(User, grant.user_id)
        if not member or member.org_id != user.org_id or grant.action_type not in ACTIONS:
            raise HTTPException(400, '用户或操作类型无效')
        if grant.service == '*':
            if grant.resource != '*':
                raise HTTPException(400, '整个系统授权必须明确使用通配目标')
        else:
            service = services.get(grant.service)
            if not service:
                raise HTTPException(400, '服务不存在或未启用')
            resource = service.config.get('container') or service.config.get('systemd_unit') or service.name
            if grant.resource != resource:
                raise HTTPException(400, '目标与登记配置不一致')
    previous = dict(system.restart_policy or {})
    previous.update(operation_grants=[g.model_dump() for g in body.grants], operation_grants_version=1)
    system.restart_policy = previous
    db.add(system)
    record_audit_event(db, org_id=user.org_id, system_id=system.id, actor_type='user', actor_id=str(user.id),
        event_type='operation.grants_updated', target_type='system', target_id=str(system.id),
        status='success', input={'grants': previous['operation_grants']}, output={})
    db.commit()
    return get_grants(system_id, db, user)


@router.get('/{system_id}/workflow/{workflow_id}/confirmation')
def get_challenge(system_id: int, workflow_id: int, db: Session = Depends(get_session), user: User = Depends(get_current_user)):
    system = require_system(db, system_id, user.org_id)
    row = db.get(ActionWorkflow, workflow_id)
    if not row or row.system_id != system.id or row.org_id != user.org_id:
        raise HTTPException(404, '操作不存在')
    return challenge(row, system)
