"""Catalog browsing and target confirmation; no raw query or local fallback."""
import json
from datetime import datetime, timezone

from sqlmodel import select

from app.core.security import decrypt_sensitive_fields, encrypt_sensitive_fields
from app.models.collectors import Collector
from app.models.systems import MonitoredSystem
from app.services.audit import record_audit_event
from app.services.prometheus_access import setup
from app.services.systems.service import require_system
from prometheus_catalog import endpoint_identity, target_labels, prepare

MONITOR_SERVICES = frozenset({'mysql', 'mq', 'frontend', 'backend', 'worker', 'redis'})


def service_bindings(session, system_id, org_id):
    scope = status(session, system_id, org_id)['scope']
    if not scope:
        return {}
    system = require_system(session, system_id, org_id)
    entries = decrypt_sensitive_fields(system.infra or {}).get('prometheus_service_bindings') or {}
    return {name: entry for name, entry in entries.items()
        if entry.get('scope_confirmed_at') == scope['confirmed_at']
        and entry.get('collector_id') == scope['collector_id']
        and entry.get('target') in scope['targets']}


def bind_service(session, system_id, org_id, name, target, target_id, actor_id):
    if name not in MONITOR_SERVICES:
        raise ValueError('请选择支持的监控服务')
    target = target_labels(target)
    scope = status(session, system_id, org_id)['scope']
    if not scope or target not in scope['targets']:
        raise ValueError('请先确认该指标来源属于当前系统')
    result = query(session, system_id, org_id, metric='algp_resource_running', target=target, labels={'target_id': target_id})
    rows = result.get('rows', [])
    if result.get('status') != 'samples_available' or result.get('has_more') or len(rows) != 1 or rows[0]['samples'][0]['status'] != 'current':
        raise ValueError('本次未能确认该服务编号，请刷新监控后重试')
    system = session.exec(select(MonitoredSystem).where(
        MonitoredSystem.id == system_id, MonitoredSystem.org_id == org_id,
    ).with_for_update().execution_options(populate_existing=True)).first()
    if system is None:
        raise LookupError('系统不存在')
    infra = decrypt_sensitive_fields(system.infra or {})
    if infra.get('prometheus_scope') != scope:
        raise ValueError('指标读取范围已变化，请刷新后重试')
    entries = dict(infra.get('prometheus_service_bindings') or {})
    if any(other != name and entry.get('scope_confirmed_at') == scope['confirmed_at']
           and entry.get('target') == target and entry.get('target_id') == target_id for other, entry in entries.items()):
        raise ValueError('这个编号已经对应另一项服务')
    entry = {'target': target, 'target_id': target_id,
        'scope_confirmed_at': scope['confirmed_at'], 'collector_id': scope['collector_id']}
    entries[name] = entry
    infra['prometheus_service_bindings'] = entries
    system.infra = encrypt_sensitive_fields(infra)
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='prometheus.service_bound', target_type='system', target_id=system_id,
        output={'service': name, 'target': target, 'target_id': target_id})
    session.commit()
    return entry


def _reply(response):
    if not response.get('ok'):
        text = str(response.get('result') or '')
        if response.get('mode') == 'platform':
            return {'status': 'configuration_changed' if response.get('code') == 'configuration_changed' else 'query_failed',
                    'detail': text[:500], 'mode': 'platform'}
        upgrade = '未知命令' in text or '不支持' in text
        return {'status': 'collector_upgrade_required' if upgrade else 'collector_offline' if 'offline' in text or '离线' in text else 'query_failed',
            'detail': '自动目录需要目标采集器0.3.5，请升级完整包' if upgrade else '目标采集器或Prometheus未返回数据；不会改查本机',
            'technical_detail': text[:300]}
    found = response.get('result')
    if not isinstance(found, dict) or found.get('version') != 2:
        return {'status': 'collector_upgrade_required', 'detail': '目录协议不支持，请升级采集器0.3.5'}
    return found


def live_targets(session, system_id, org_id):
    _, _, service, command = setup(session, system_id, org_id)
    return _reply(command('prometheus_catalog', {'action': 'targets', 'service': service['name']}))


def discover(session, system_id, org_id, actor_id):
    from app.services import prometheus_connection as direct
    system = require_system(session, system_id, org_id)
    if direct.is_platform(system):
        result = direct.test_connection(session, system_id, org_id, actor_id)
        return {**result, 'version': 2, 'status': 'targets_discovered' if result['ok'] else 'query_failed'}
    system, descriptor, service, command = setup(session, system_id, org_id)
    response = command('prometheus_catalog', {'action': 'targets', 'service': service['name']})
    found = _reply(response)
    if found.get('status') != 'targets_discovered':
        return found
    collector = session.get(Collector, response.get('collector_id')) if response.get('collector_id') else None
    if not collector or collector.system_id != system_id or collector.org_id != org_id:
        raise ValueError('发现结果缺少有效的原采集器身份')
    found = {**found, 'collector_id': collector.id, 'endpoint_identity': endpoint_identity(descriptor),
        'discovered_at': datetime.now(timezone.utc).isoformat()}
    infra = decrypt_sensitive_fields(system.infra or {})
    infra['prometheus_catalog_discovery'] = found
    system.infra = encrypt_sensitive_fields(infra)
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='prometheus.catalog_discovered', target_type='system', target_id=system_id,
        output={'collector_id': collector.id, 'targets': len(found.get('targets', []))})
    session.commit()
    return found


def confirm_scope(session, system_id, org_id, targets, actor_id):
    from app.services import prometheus_connection as direct
    system = require_system(session, system_id, org_id)
    if direct.is_platform(system):
        direct.confirm(session, system_id, org_id, targets, actor_id)
        return (system.infra or {})['prometheus_scope']
    system, descriptor, _, _ = setup(session, system_id, org_id)
    infra = decrypt_sensitive_fields(system.infra or {})
    found = infra.get('prometheus_catalog_discovery') or {}
    if found.get('endpoint_identity') != endpoint_identity(descriptor) or not found.get('discovered_at'):
        raise ValueError('请先重新读取当前Prometheus目标')
    if (datetime.now(timezone.utc) - datetime.fromisoformat(found['discovered_at'])).total_seconds() > 1800:
        raise ValueError('目标发现超过30分钟，请重新读取')
    collector = session.get(Collector, found.get('collector_id')) if found.get('collector_id') else None
    if not collector or collector.system_id != system_id or collector.org_id != org_id:
        raise ValueError('发现采集器身份已失效，请重新读取')
    if not isinstance(targets, list) or not 1 <= len(targets) <= 10:
        raise ValueError('请选择1～10个属于本系统的目标')
    targets = [target_labels(t) for t in targets]
    if any(t not in [row['labels'] for row in found.get('targets', [])] for t in targets):
        raise ValueError('目标不属于本次发现结果')
    if len({json.dumps(t, sort_keys=True) for t in targets}) != len(targets):
        raise ValueError('目标不能重复')
    scope = {'collector_id': collector.id, 'endpoint_identity': found['endpoint_identity'], 'targets': targets,
        'confirmed_by': actor_id, 'confirmed_at': datetime.now(timezone.utc).isoformat()}
    infra['prometheus_scope'] = scope
    system.infra = encrypt_sensitive_fields(infra)
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='prometheus.scope_confirmed', target_type='system', target_id=system_id, output={'targets': targets})
    session.commit()
    return scope


def status(session, system_id, org_id):
    system = require_system(session, system_id, org_id)
    infra = decrypt_sensitive_fields(system.infra or {})
    from app.repositories.systems import list_enabled_services_for_system
    from app.services.descriptors.builder import system_to_descriptor
    from app.services import prometheus_connection as direct
    try:
        services = list_enabled_services_for_system(session, system_id)
        if direct.is_platform(system):
            direct.config_for(system, tested=True)
            descriptor = direct.descriptor_for(system, services)
        else:
            descriptor = system_to_descriptor(system, services)
        endpoint = endpoint_identity(descriptor)
    except ValueError:
        endpoint = None
    scope = infra.get('prometheus_scope') or {}
    discovery = infra.get('prometheus_catalog_discovery') or {}
    return {
        'discovery': discovery if endpoint and discovery.get('endpoint_identity') == endpoint else None,
        'scope': scope if endpoint and scope.get('endpoint_identity') == endpoint else None,
    }


def query(session, system_id, org_id, **args):
    try:
        if args.get('action', 'search') not in {'search', 'read'}:
            raise ValueError('查询只允许search/read，目标发现须由运维配置入口执行')
        _, descriptor, service, command = setup(session, system_id, org_id)
        args['service'] = service['name']
        validated = prepare(descriptor, args)
    except ValueError as exc:
        return {'status': 'scope_or_arguments_required', 'detail': str(exc)}
    result = _reply(command('prometheus_catalog', validated))
    if result.get('status') in {'catalog_available', 'samples_available', 'no_current_samples', 'metric_not_found'}:
        result['source'] = {'system_id': system_id, 'collector_id': (descriptor['infra']['prometheus_scope'])['collector_id'],
            'endpoint_identity': endpoint_identity(descriptor), 'mode': 'platform' if descriptor['infra']['prometheus_scope'].get('mode') == 'platform' else 'collector',
            'name': '目标系统Prometheus'}
    return result


def bounded(result):
    """Protect model context; never silently cut samples in a single series."""
    while len(json.dumps(result, ensure_ascii=False, default=str)) > 10000:
        if len(result.get('metrics', [])) > 1:
            result['metrics'].pop()
            result['next_offset'] = result.get('offset', 0) + len(result['metrics'])
        elif len(result.get('rows', [])) > 1:
            result['rows'].pop(); result['has_more'] = True
        else:
            return json.dumps({'status': 'response_too_large', 'detail': '单条结果过大；请缩短区间、增大步长或增加精确标签，不把截断样本当全量'}, ensure_ascii=False)
    return json.dumps(result, ensure_ascii=False, default=str)
