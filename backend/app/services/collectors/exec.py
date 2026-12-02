"""Application service for collector command execution."""
import logging

from sqlmodel import Session

from app.models.collectors import Collector
from app.repositories.collectors import get_first_collector_for_system, list_collectors_for_system
from app.schemas import CollectorExecRequest, CollectorExecResponse
from app.services.realtime.websocket import manager
from app.services.systems.service import require_system

log = logging.getLogger(__name__)

ALLOWED_COLLECTOR_COMMANDS = {
    "fetch_logs", "search_logs", "health_check", "query_prometheus", "query_prometheus_range", 'prometheus_discover', 'prometheus_catalog',
    "run_redis_command", "run_kafka_command", "restart_container", "restart_systemd",
}


def select_online_collector(session: Session, system_id: int) -> Collector | None:
    """Choose a connected collector, preferring the most recently reported one."""
    collectors = list_collectors_for_system(session, system_id)
    connected = [collector for collector in collectors if manager.is_connected(collector.id)]
    if connected:
        return max(
            connected,
            key=lambda item: (item.last_seen is not None, item.last_seen, item.id or 0),
        )
    return get_first_collector_for_system(session, system_id)


async def execute_collector_command(
    session: Session,
    system_id: int,
    org_id: int,
    body: CollectorExecRequest,
) -> CollectorExecResponse:
    if body.cmd not in ALLOWED_COLLECTOR_COMMANDS:
        allowed = ", ".join(sorted(ALLOWED_COLLECTOR_COMMANDS))
        raise ValueError(f"不支持的命令「{body.cmd}」，可用: {allowed}")
    if body.cmd in {'restart_container','restart_systemd'}:
        raise PermissionError('重启需先生成申请并审批，通用命令接口不再执行重启')

    system = require_system(session, system_id, org_id)
    if body.collector_id is not None:
        collector = session.get(Collector, body.collector_id)
        if not collector or collector.system_id != system_id or collector.org_id != org_id:
            raise LookupError("采集器不存在或不属于当前系统")
    else:
        collector = select_online_collector(session, system_id)
    pinned = metric_collector_id(system, body.cmd)
    if pinned:
        if body.collector_id is not None and body.collector_id != pinned:
            raise ValueError('指标已绑定原采集器，不能临时切换执行方')
        collector = session.get(Collector, pinned)
        if not collector or collector.system_id != system_id or collector.org_id != org_id:
            raise ValueError('绑定的采集器不属于当前系统')
    if not collector:
        raise LookupError("该系统还没有采集器，请先在控制台创建")
    _require_connected(collector)
    args = prepare_metric_command(session, system, body.cmd, body.args)
    result = await manager.send_command(collector.id, body.cmd, args)
    log.info(f"[exec] system={system_id} cmd={body.cmd} ok={result.get('ok')}")
    return CollectorExecResponse(
        ok=result.get("ok", False),
        result=result.get("result", ""),
        collector_id=collector.id,
    )


def _require_connected(collector: Collector) -> None:
    if not manager.is_connected(collector.id):
        raise RuntimeError("采集器当前离线（WebSocket 未连接），请确认采集器进程正在运行")


def prepare_metric_command(session, system, command, args):
    """Fence even legacy collectors at the platform's last dispatch boundary."""
    if command == 'prometheus_catalog':
        from prometheus_catalog import prepare
        from app.repositories.systems import list_enabled_services_for_system
        from app.services.descriptors.builder import system_to_descriptor
        descriptor = system_to_descriptor(system, list_enabled_services_for_system(session, system.id))
        return prepare(descriptor, args)
    if system.local or command not in {'query_prometheus', 'query_prometheus_range', 'prometheus_discover'}:
        return args
    from app.repositories.systems import list_enabled_services_for_system
    from app.services.descriptors.builder import system_to_descriptor
    from app.services.descriptors.prometheus import find_prometheus_service
    from connectors.prometheus import bind_promql
    descriptor = system_to_descriptor(system, list_enabled_services_for_system(session, system.id))
    service = find_prometheus_service(descriptor)
    if not service or args.get('service') not in ('', None, service['name']):
        raise ValueError('指标服务不属于当前系统的唯一Prometheus目标')
    result = {**args, 'service': service['name']}
    if command != 'prometheus_discover':
        result['query'] = bind_promql(descriptor, str(args.get('query', '')))
    return result


def metric_collector_id(system, command):
    if command == 'prometheus_catalog':
        from app.core.security import decrypt_sensitive_fields
        infra = decrypt_sensitive_fields(getattr(system, 'infra', {}) or {})
        return (infra.get('prometheus_scope') or infra.get('prometheus_binding') or {}).get('collector_id')
    if system.local or command not in {'query_prometheus', 'query_prometheus_range'}:
        return None
    from app.core.security import decrypt_sensitive_fields
    return (decrypt_sensitive_fields(system.infra or {}).get('prometheus_binding') or {}).get('collector_id')
