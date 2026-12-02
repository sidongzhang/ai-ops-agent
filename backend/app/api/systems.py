"""系统注册 CRUD。所有操作严格按当前用户的 org 隔离。"""
import httpx

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlmodel import Session

from ..core.database import get_session
from ..core.deps import get_current_org_id, get_current_user, require_operator
from ..models.auth import User
from ..schemas import (
    NotifyConfig,
    MonitoringConfig,
    RestartPolicyOut,
    RestartExecuteIn,
    RestartExecuteOut,
    RestartPolicyUpdate,
    ServiceIn,
    ServiceOut,
    ServiceProbeOut,
    SystemCreate,
    SystemOut,
)
from ..services.notifications.config import send_test_notification
from ..services.systems.service import (
    add_service as add_service_record,
    create_system as create_system_record,
    delete_system as delete_system_record,
    delete_service as delete_service_record,
    enable_service_draft as enable_service_draft_record,
    execute_registered_service_restart as execute_registered_service_restart_record,
    get_decrypted_notify,
    get_system as get_system_detail,
    list_systems as list_system_records,
    test_service_draft as test_service_draft_record,
    get_restart_policy as get_restart_policy_record,
    update_service_draft as update_service_draft_record,
    update_restart_policy as update_restart_policy_config,
    update_notify as update_notify_config,
    get_monitoring_config,
    require_system,
    update_monitoring_config,
)

router = APIRouter(prefix="/systems", tags=["systems"])

class UnknownRestartResolution(BaseModel):
    password: str = Field(default="", repr=False, max_length=1024)
    note: str
    confirmed_no_active_execution: bool

@router.post('/{system_id}/workflow/{workflow_id}/acknowledge-unknown')
def acknowledge_unknown_restart(system_id:int,workflow_id:int,body:UnknownRestartResolution,
    session:Session=Depends(get_session),org_id:int=Depends(get_current_org_id),user:User=Depends(require_operator)):
    from ..models.workflows import ActionWorkflow
    from ..services.workflows.reliable import acknowledge_unknown
    from ..services.workflows.service import to_workflow_out
    workflow=session.get(ActionWorkflow,workflow_id)
    if not workflow or workflow.org_id!=org_id or workflow.system_id!=system_id:
        raise HTTPException(404,'申请不存在')
    if not body.confirmed_no_active_execution:
        raise HTTPException(400,'须先核实旧操作不再执行，并确认可能重复重启的风险')
    from ..services.workflows.confirmation import password_check
    password_check(session,user,body.password)
    try:acknowledge_unknown(session,workflow,user,body.note)
    except PermissionError as exc:raise HTTPException(403,str(exc))
    except ValueError as exc:raise HTTPException(400,str(exc))
    return to_workflow_out(workflow)


class DailyReportConfigIn(BaseModel):
    enabled: bool


@router.post("", response_model=SystemOut, status_code=status.HTTP_201_CREATED)
def create_system(body: SystemCreate, session: Session = Depends(get_session),
                  org_id: int = Depends(get_current_org_id),
                  user: User = Depends(require_operator)):
    try:
        return create_system_record(
            session,
            org_id,
            body,
            creator_user_id=user.id,
            current_user=user,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


@router.get("", response_model=list[SystemOut])
def list_systems(session: Session = Depends(get_session),
                 org_id: int = Depends(get_current_org_id),
                 user: User = Depends(get_current_user)):
    return list_system_records(session, org_id, user)


@router.get("/{system_id}", response_model=SystemOut)
def get_system(system_id: int, session: Session = Depends(get_session),
               org_id: int = Depends(get_current_org_id),
               user: User = Depends(get_current_user)):
    try:
        return get_system_detail(session, system_id, org_id, user)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))


@router.get("/{system_id}/daily-report")
def get_daily_report_config(
    system_id: int,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(get_current_user),
):
    try:
        system = get_system_detail(session, system_id, org_id, user)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    config = (system.infra or {}).get("daily_report") or {}
    return {"enabled": bool(config.get("enabled", False)), "timezone": "Asia/Shanghai", "send_at": "08:00"}


@router.put("/{system_id}/daily-report")
def update_daily_report_config(
    system_id: int,
    body: DailyReportConfigIn,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(require_operator),
):
    try:
        system = require_system(session, system_id, org_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    infra = dict(system.infra or {})
    infra["daily_report"] = {"enabled": body.enabled}
    system.infra = infra
    session.add(system)
    session.commit()
    session.refresh(system)
    return {"enabled": body.enabled, "timezone": "Asia/Shanghai", "send_at": "08:00"}


@router.delete("/{system_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_system(system_id: int,
                  session: Session = Depends(get_session),
                  org_id: int = Depends(get_current_org_id),
                  user: User = Depends(require_operator)):
    try:
        delete_system_record(session, system_id, org_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


@router.post("/{system_id}/services", response_model=ServiceOut, status_code=status.HTTP_201_CREATED)
def add_service(system_id: int, body: ServiceIn,
                session: Session = Depends(get_session),
                org_id: int = Depends(get_current_org_id),
                user: User = Depends(require_operator)):
    try:
        return add_service_record(session, system_id, org_id, body, actor_id=str(user.id))
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


@router.put("/{system_id}/services/{service_id}", response_model=ServiceOut)
def update_service_draft(
    system_id: int,
    service_id: int,
    body: ServiceIn,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(require_operator),
):
    try:
        return update_service_draft_record(
            session, system_id, service_id, org_id, body, actor_id=str(user.id)
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


from app.schemas.systems import HttpHealthConfigIn
from app.services.systems.lifecycle import configure_http_health


@router.put('/{system_id}/services/{service_id}/http-health', response_model=ServiceOut)
def update_http_health(system_id: int, service_id: int, body: HttpHealthConfigIn,
                       session: Session = Depends(get_session),
                       org_id: int = Depends(get_current_org_id),
                       user: User = Depends(require_operator)):
    try:
        return configure_http_health(session, system_id, service_id, org_id, body.config, actor_id=str(user.id))
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


@router.post("/{system_id}/services/{service_id}/test", response_model=ServiceProbeOut)
async def test_service_draft(
    system_id: int,
    service_id: int,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(require_operator),
):
    try:
        return await test_service_draft_record(
            session, system_id, service_id, org_id, actor_id=str(user.id)
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


@router.post("/{system_id}/services/{service_id}/enable", response_model=ServiceOut)
def enable_service_draft(
    system_id: int,
    service_id: int,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(require_operator),
):
    try:
        return enable_service_draft_record(
            session, system_id, service_id, org_id, actor_id=str(user.id)
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


@router.post("/{system_id}/services/{service_id}/enable-monitoring-unavailable", response_model=ServiceOut)
def enable_unavailable_service_monitoring(
    system_id: int,
    service_id: int,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(require_operator),
):
    """显式把当前不可达/测试失败的服务纳入监控。

    不篡改 probe_status/detail；启用后在线 Collector 会持续探测并上报告警。
    这是“监控一个当前故障服务”的合法路径，与“测试通过后启用”分开审计。
    """
    from ..models.systems import Service
    from ..services.systems.service import require_system

    system = require_system(session, system_id, org_id)
    service = session.get(Service, service_id)
    if not service or service.system_id != system.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "服务不存在")
    if service.enabled:
        return service
    service.enabled = True
    session.add(service)
    from ..services.audit import record_audit_event

    record_audit_event(
        session,
        org_id=org_id,
        system_id=system.id,
        event_type="service.monitoring_enabled_unavailable",
        actor_type="user",
        actor_id=str(user.id),
        target_type="service",
        target_id=service.id,
        status="warning",
        output={"name": service.name, "probe_status": service.probe_status,
                "probe_detail": service.probe_detail,
                "note": "operator explicitly enabled monitoring while unavailable"},
    )
    session.commit()
    session.refresh(service)
    return service


@router.delete("/{system_id}/services/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_service(system_id: int, service_id: int,
                   session: Session = Depends(get_session),
                   org_id: int = Depends(get_current_org_id),
                   user: User = Depends(require_operator)):
    try:
        delete_service_record(
            session, system_id, service_id, org_id, actor_id=str(user.id)
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))


@router.post("/{system_id}/services/restart", response_model=RestartExecuteOut,status_code=status.HTTP_202_ACCEPTED)
async def restart_service(
    system_id: int,
    body: RestartExecuteIn,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(require_operator),
):
    try:
        return await execute_registered_service_restart_record(
            session,
            system_id,
            org_id,
            body.service,
            user,
            actor_id=str(user.id),
        )
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except PermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    except RuntimeError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))


@router.put("/{system_id}/notify", response_model=dict)
def update_notify(system_id: int, body: NotifyConfig,
                  session: Session = Depends(get_session),
                  org_id: int = Depends(get_current_org_id),
                  user: User = Depends(require_operator)):
    try:
        return update_notify_config(session, system_id, org_id, body)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))


@router.get("/{system_id}/monitoring", response_model=MonitoringConfig)
def read_monitoring(
    system_id: int,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
):
    try:
        return get_monitoring_config(require_system(session, system_id, org_id))
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))


@router.put("/{system_id}/monitoring", response_model=MonitoringConfig)
def write_monitoring(
    system_id: int,
    body: MonitoringConfig,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(require_operator),
):
    try:
        return update_monitoring_config(session, system_id, org_id, body, actor_id=str(user.id))
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))


@router.post("/{system_id}/notify/test", status_code=status.HTTP_200_OK)
def test_notify(system_id: int,
                session: Session = Depends(get_session),
                org_id: int = Depends(get_current_org_id),
                user: User = Depends(require_operator)):
    try:
        system_name, cfg = get_decrypted_notify(session, system_id, org_id)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))

    try:
        results = send_test_notification(system_name, cfg)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    except httpx.RequestError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"请求失败: {exc}")
    except Exception as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"发送失败: {exc}")
    return {"ok": True, "message": "测试通知已发送", "channels": results}



@router.get("/{system_id}/restart-policy", response_model=RestartPolicyOut)
def read_restart_policy(
    system_id: int,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(get_current_user),
):
    try:
        return get_restart_policy_record(session, system_id, org_id, user)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))

@router.put("/{system_id}/restart-policy", response_model=RestartPolicyOut)
def update_restart_policy(
    system_id: int,
    body: RestartPolicyUpdate,
    session: Session = Depends(get_session),
    org_id: int = Depends(get_current_org_id),
    user: User = Depends(get_current_user),
):
    try:
        return update_restart_policy_config(session, system_id, org_id, user, body)
    except LookupError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc))
    except PermissionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc))
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))


from app.services.systems.restart_target import RestartTargetIn, configure_target

@router.put('/{system_id}/services/{service_id}/restart-target', response_model=ServiceOut)
def update_restart_target(system_id:int,service_id:int,body:RestartTargetIn,
    session:Session=Depends(get_session),org_id:int=Depends(get_current_org_id),user:User=Depends(require_operator)):
    try:return configure_target(session,system_id,service_id,org_id,body,user)
    except PermissionError as exc:raise HTTPException(403,str(exc))
    except LookupError as exc:raise HTTPException(404,str(exc))
