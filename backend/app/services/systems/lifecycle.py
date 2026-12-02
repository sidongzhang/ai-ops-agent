"""服务注册生命周期：新增/编辑/测试/启用/删除与授权重启执行。

从 systems/service.py 拆出——服务从「草稿 → 测试通过 → 启用」的规则（后端强制测试
通过才能启用、配置变更需重测）集中在这里，便于单独理解与测试。
"""
from datetime import datetime, timezone

from sqlmodel import Session

from app.core.security import encrypt_sensitive_fields
from app.models.auth import User
from app.models.systems import MonitoredSystem, Service
from app.repositories.systems import get_service_for_system, list_services_for_system
from app.schemas import (
    RestartExecuteOut,
    ServiceIn,
    ServiceOut,
    ServiceProbeOut,
)
from app.services.audit import record_audit_event
from app.services.descriptors.builder import service_to_descriptor, system_to_descriptor
from app.services.descriptors.runtime import get_connector
from app.services.realtime.websocket import manager
from app.services.systems.access import get_primary_collector, require_system
from app.services.systems.restart import (
    has_restart_permission,
)
from app.services.systems.views import service_out


def probe_service(system: MonitoredSystem, service: Service) -> tuple[bool, str]:
    descriptor = system_to_descriptor(system, [])
    service_descriptor = service_to_descriptor(service)
    try:
        return get_connector(service_descriptor, descriptor).health()
    except Exception as exc:  # noqa: BLE001
        return False, f"检查失败: {exc}"


def configure_http_health(session: Session, system_id: int, service_id: int,
                          org_id: int, config: dict, *, actor_id: str = '') -> ServiceOut:
    """只更新探活字段，保留凭据、执行目标等配置；不探活、不发通知。"""
    require_system(session, system_id, org_id)
    from app.services.diagnostics.chats import lock_system
    lock_system(session, system_id, org_id)
    from app.schemas.systems import HttpHealthConfigIn
    validated = HttpHealthConfigIn(config=config).config
    service = get_service_for_system(session, system_id, service_id)
    if not service:
        raise LookupError('服务不存在')
    if service.connector != 'http':
        raise ValueError('仅 HTTP 服务可配置此规则')
    merged = dict(service.config or {})
    for key in ('expected_status_codes', 'json_check'):
        merged.pop(key, None)
    merged.update(validated)
    service.config = merged
    service.probe_status = 'draft'
    service.probe_detail = ''
    service.tested_at = None
    session.add(service)
    record_audit_event(session, org_id=org_id, system_id=system_id,
                       event_type='service.http_health_configured', actor_type='user', actor_id=actor_id,
                       target_type='service', target_id=service_id,
                       input={'expected_status_codes': validated.get('expected_status_codes'),
                              'json_check_enabled': validated.get('json_check') is not None})
    session.commit()
    session.refresh(service)
    return service_out(service)


def add_service(
    session: Session,
    system_id: int,
    org_id: int,
    body: ServiceIn,
    *,
    actor_id: str = "",
) -> ServiceOut:
    system = require_system(session, system_id, org_id)
    if not body.name.strip():
        raise ValueError("服务名称不能为空")
    service = Service(
        system_id=system.id,
        name=body.name.strip(),
        connector=body.connector,
        config=encrypt_sensitive_fields(body.config),
        enabled=False,
        probe_status="draft",
    )
    session.add(service)
    session.flush()
    record_audit_event(
        session,
        org_id=org_id,
        system_id=system.id,
        event_type="service.draft_created",
        actor_type="user",
        actor_id=actor_id,
        target_type="service",
        target_id=service.id,
        input={"name": service.name, "connector": service.connector},
    )
    session.commit()
    session.refresh(service)
    return service_out(service)


def update_service_draft(
    session: Session,
    system_id: int,
    service_id: int,
    org_id: int,
    body: ServiceIn,
    *,
    actor_id: str = "",
) -> ServiceOut:
    system = require_system(session, system_id, org_id)
    service = get_service_for_system(session, system.id, service_id)
    if not service:
        raise LookupError("服务不存在")
    if service.enabled:
        raise ValueError("已启用服务不能通过草稿接口修改")
    if not body.name.strip():
        raise ValueError("服务名称不能为空")
    service.name = body.name.strip()
    service.connector = body.connector
    service.config = encrypt_sensitive_fields(body.config)
    service.probe_status = "draft"
    service.probe_detail = ""
    service.tested_at = None
    session.add(service)
    record_audit_event(
        session,
        org_id=org_id,
        system_id=system.id,
        event_type="service.draft_updated",
        actor_type="user",
        actor_id=actor_id,
        target_type="service",
        target_id=service.id,
        input={"name": service.name, "connector": service.connector},
    )
    session.commit()
    session.refresh(service)
    return service_out(service)


async def test_service_draft(
    session: Session,
    system_id: int,
    service_id: int,
    org_id: int,
    *,
    actor_id: str = "",
) -> ServiceProbeOut:
    system = require_system(session, system_id, org_id)
    service = get_service_for_system(session, system.id, service_id)
    if not service:
        raise LookupError("服务不存在")
    if service.enabled:
        raise ValueError("服务已启用，无需重复执行启用前测试")
    if not system.local:
        collector = get_primary_collector(session, system.id)
        if not collector:
            raise ValueError("远程系统请先安装并连接采集器")
        if not manager.is_connected(collector.id):
            raise ValueError("采集器当前离线，请先启动采集器")
        try:
            response = await manager.send_command(
                collector.id,
                "health_check",
                {"service": service.name},
            )
        except Exception as exc:
            detail = str(exc).strip() or repr(exc)
            raise ValueError(f"远程采集器执行失败：{detail}") from exc
        items = response.get("result", []) if response.get("ok") else []
        item = next((entry for entry in items if entry.get("name") == service.name), None)
        ok = bool(response.get("ok") and item and item.get("ok"))
        detail = item.get("detail", "远程服务未返回状态") if item else str(response.get("result", "远程测试失败"))
    else:
        ok, detail = probe_service(system, service)
    tested_at = datetime.now(timezone.utc)
    service.probe_status = "passed" if ok else "failed"
    service.probe_detail = detail
    service.tested_at = tested_at
    session.add(service)
    record_audit_event(
        session,
        org_id=org_id,
        system_id=system.id,
        event_type="service.probe_tested",
        actor_type="user",
        actor_id=actor_id,
        target_type="service",
        target_id=service.id,
        status="success" if ok else "failed",
        input={"name": service.name, "connector": service.connector},
        output={"ok": ok, "detail": detail},
    )
    session.commit()
    session.refresh(service)
    return ServiceProbeOut(
        service_id=service.id,
        name=service.name,
        connector=service.connector,
        ok=ok,
        detail=detail,
        tested_at=tested_at.isoformat(),
    )


def enable_service_draft(
    session: Session,
    system_id: int,
    service_id: int,
    org_id: int,
    *,
    actor_id: str = "",
) -> ServiceOut:
    system = require_system(session, system_id, org_id)
    service = get_service_for_system(session, system.id, service_id)
    if not service:
        raise LookupError("服务不存在")
    if service.enabled:
        return service_out(service)
    if service.probe_status != "passed":
        raise ValueError("服务必须测试通过后才能启用")
    service.enabled = True
    session.add(service)
    record_audit_event(
        session,
        org_id=org_id,
        system_id=system.id,
        event_type="service.enabled",
        actor_type="user",
        actor_id=actor_id,
        target_type="service",
        target_id=service.id,
        output={"name": service.name, "probe_detail": service.probe_detail},
    )
    session.commit()
    session.refresh(service)
    return service_out(service)


def delete_service(
    session: Session,
    system_id: int,
    service_id: int,
    org_id: int,
    *,
    actor_id: str = "",
) -> None:
    require_system(session, system_id, org_id)
    service = get_service_for_system(session, system_id, service_id)
    if not service:
        raise LookupError("服务不存在")
    record_audit_event(
        session,
        org_id=org_id,
        system_id=system_id,
        event_type="service.deleted",
        actor_type="user",
        actor_id=actor_id,
        target_type="service",
        target_id=service.id,
        input={"name": service.name, "enabled": service.enabled},
    )
    session.delete(service)
    session.commit()


async def execute_registered_service_restart(
    session: Session,
    system_id: int,
    org_id: int,
    service_name: str,
    current_user: User,
    *,
    actor_id: str = "",
) -> RestartExecuteOut:
    # This endpoint now creates an approval request; it never executes a restart.
    from app.services.workflows.conversation import prepare_repair,repair_intent
    from app.services.workflows.service import get_workflow
    system=require_system(session,system_id,org_id)
    if not has_restart_permission(current_user,system):
        raise PermissionError('当前用户没有该系统的重启权限')
    matches=[s for s in list_services_for_system(session,system_id) if s.enabled and s.name==service_name]
    if len(matches)!=1:raise LookupError('服务不存在或对象不唯一')
    question='申请重启 '+service_name
    if repair_intent(question)!=('restart',service_name):raise ValueError('服务名称无法安全匹配重启申请，请使用明确的单一服务名称')
    proposal=prepare_repair(session,system,question,actor_id=str(current_user.id))
    repair=(proposal.business_context or {}).get('repair_request') or {}
    wid=repair.get('workflow_id')
    if not wid:raise ValueError(proposal.answer)
    workflow=get_workflow(session,system_id,wid,org_id)
    return RestartExecuteOut(ok=True,service=service_name,target_type=workflow.proposed_action['type'],
        target_resource=workflow.target_resource,detail='已生成重启申请，批准前不会执行',workflow_id=wid)
