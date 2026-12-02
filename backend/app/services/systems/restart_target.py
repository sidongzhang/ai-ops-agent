"""Owner-managed execution target, independent of health/credential settings."""
import re
from typing import Literal
from pydantic import BaseModel, Field, model_validator
from sqlmodel import Session
from app.models.auth import User
from app.models.systems import Service
from app.services.systems.service import require_system
from app.services.systems.views import service_out
from app.services.audit import record_audit_event

class RestartTargetIn(BaseModel):
    target_type: Literal['none','container','systemd'] = 'none'
    target: str = Field(default='',max_length=200)

    @model_validator(mode='after')
    def validate_target(self):
        self.target=self.target.strip()
        if self.target_type=='none':
            if self.target:raise ValueError('关闭重启能力时目标应为空')
        elif self.target_type=='container':
            if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}',self.target):
                raise ValueError('请填写 Docker 容器名称或 ID，不填写命令、空格或路径')
        elif not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.@:-]{0,190}\.service',self.target):
            raise ValueError('请填写以 .service 结尾的 systemd 单元名称，不填写命令或路径')
        return self


def configure_target(session:Session,system_id:int,service_id:int,org_id:int,body:RestartTargetIn,user:User):
    system=require_system(session,system_id,org_id)
    if user.org_id!=org_id or user.role!='owner':raise PermissionError('仅组织 owner 可以配置重启目标')
    from app.services.diagnostics.chats import lock_system
    lock_system(session,system_id,org_id)
    service=session.get(Service,service_id)
    if not service or service.system_id!=system.id:raise LookupError('服务不存在')
    if body.target_type != 'none':
        from app.core.shared_path import ensure_shared_path
        ensure_shared_path()
        from operation_boundaries import assert_business_target
        assert_business_target(body.target_type, body.target, platform_host=system.local)
    config=dict(service.config or {})
    old={k:config.get(k,'') for k in ('container','systemd_unit')}
    for key in ('container','systemd_unit'):config.pop(key,None)
    if body.target_type!='none':config['container' if body.target_type=='container' else 'systemd_unit']=body.target
    service.config=config;session.add(service)
    record_audit_event(session,org_id=org_id,system_id=system_id,actor_type='user',actor_id=str(user.id),
        event_type='service.restart_target_updated',target_type='service',target_id=str(service_id),
        status='success',input={'previous':old},output={'target_type':body.target_type,'target':body.target})
    session.commit();session.refresh(service)
    return service_out(service)
