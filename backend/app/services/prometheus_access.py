"""Discovery, explicit administrator binding and fixed scoped metric queries."""
from datetime import datetime, timezone

from app.core.security import encrypt_sensitive_fields, decrypt_sensitive_fields
from app.repositories.systems import list_enabled_services_for_system
from app.services.descriptors.builder import system_to_descriptor
from app.services.systems.service import require_system
from app.services.audit import record_audit_event
from app.core.shared_path import ensure_shared_path

ensure_shared_path()
from connectors.prometheus import find_prometheus_service, endpoint_identity, bound_queries, selector, mysql_service_identity  # noqa: E402


def setup(session, system_id, org_id):
    system = require_system(session, system_id, org_id)
    from app.services import prometheus_connection as direct
    services = list_enabled_services_for_system(session, system_id)
    descriptor = direct.descriptor_for(system, services) if direct.is_platform(system) else system_to_descriptor(system, services)
    service = find_prometheus_service(descriptor)
    if not service:
        raise ValueError('未登记唯一的Prometheus服务')
    if direct.is_platform(system):
        return system, descriptor, service, direct.command_for(session, system, descriptor)
    from app.services.diagnostics.tool_providers import _remote_command
    command = _remote_command(session, system)
    if command is None:
        raise ValueError('此发现功能面向外部采集器；平台本机托管不改变原有查询方式')
    return system, descriptor, service, command


def discover(session, system_id, org_id, actor_id):
    system, descriptor, service, command = setup(session, system_id, org_id)
    response = command('prometheus_discover', {'service': service['name']})
    if not response.get('ok'):
        reason = str(response.get('result') or '未知失败')
        offline = '离线' in reason or 'offline' in reason
        upgrade = '未知命令' in reason or '不支持' in reason
        return {'status': 'collector_offline' if offline else 'collector_upgrade_required' if upgrade else 'query_failed',
            'detail': '目标采集器当前离线，暂时无法发现指标' if offline else '当前采集器不支持指标发现，请升级' if upgrade else '目标Prometheus查询失败，未取得发现结果',
            'technical_detail': reason,
            'guidance': '请在目标电脑启动0.3.4或更新版本的采集器；不会改查平台本机或业务数据库'}
    found = response.get('result')
    if not isinstance(found, dict) or not isinstance(found.get('series'), dict) or not response.get('collector_id'):
        return {'status': 'query_failed', 'detail': '采集器发现结果格式不正确，请检查版本'}
    data = {**found, 'collector_id': response['collector_id'], 'endpoint_identity': endpoint_identity(descriptor), 'discovered_at': datetime.now(timezone.utc).isoformat()}
    infra = decrypt_sensitive_fields(system.infra or {})
    infra['prometheus_discovery'] = data
    system.infra = encrypt_sensitive_fields(infra)
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='prometheus.discovered', target_type='system', target_id=system_id,
        output={'metric_count': len(data.get('metrics', [])), 'target_count': len(data.get('targets', []))})
    session.commit()
    return {'status': 'discovered', **data, 'binding': infra.get('prometheus_binding')}


def _match(candidates, labels):
    selector(labels)
    matches = [row for row in candidates if all(str(row.get(k, '')) == str(v) for k, v in labels.items())]
    if len(matches) != 1:
        raise ValueError('标签必须唯一匹配一个已发现实例/存储位置，不能猜测目标')
    return matches[0]


def bind(session, system_id, org_id, body, actor_id):
    system = require_system(session, system_id, org_id)
    descriptor = system_to_descriptor(system, list_enabled_services_for_system(session, system_id))
    infra = decrypt_sensitive_fields(system.infra or {})
    found = infra.get('prometheus_discovery') or {}
    from app.models.collectors import Collector
    collector = session.get(Collector, found.get('collector_id')) if found.get('collector_id') else None
    if not collector or collector.system_id != system.id or collector.org_id != system.org_id:
        raise ValueError('发现结果的采集器不属于当前系统，请重新发现')
    if found.get('endpoint_identity') != endpoint_identity(descriptor) or found.get('warnings'):
        raise ValueError('发现结果缺失、过期地址或结果不完整，请先重新发现')
    discovered = datetime.fromisoformat(found['discovered_at'])
    if (datetime.now(timezone.utc) - discovered).total_seconds() > 1800:
        raise ValueError('发现结果超过30分钟，请重新发现后确认')
    selected = next((svc for svc in descriptor['services'] if svc['name'] == body.get('service')), None)
    if not selected or selected.get('connector') != 'tcp' or not ('mysql' in selected['name'].lower() or int((selected.get('config') or {}).get('port', 0)) == 3306):
        raise ValueError('绑定的MySQL服务必须属于当前系统')
    series = found.get('series') or {}
    candidates = series.get('mysql_up') or series.get('mysql_global_status_threads_connected') or []
    mysql = dict(body.get('mysql_labels') or {})
    _match(candidates, mysql)
    storage = body.get('storage') or {}
    if storage:
        kind = storage.get('kind')
        metric = {'windows': 'windows_logical_disk_size_bytes', 'filesystem': 'node_filesystem_size_bytes'}.get(kind)
        if not metric or not str(storage.get('mapping_basis') or '').strip():
            raise ValueError('须说明MySQL数据目录与磁盘/卷的映射依据，不能仅按名称猜测')
        labels = dict(storage.get('labels') or {})
        if kind == 'windows' and not labels.get('volume'):
            raise ValueError('Windows存储须明确volume')
        if kind == 'filesystem' and not labels.get('mountpoint'):
            raise ValueError('文件系统存储须明确mountpoint')
        _match(series.get(metric, []), labels)
        storage = {'kind': kind, 'labels': labels, 'mapping_basis': str(storage['mapping_basis'])[:1000]}
    binding = {'endpoint_identity': found['endpoint_identity'], 'service': body['service'],
        'collector_id': found['collector_id'], 'mysql_service_identity': mysql_service_identity(selected),
        'mysql_labels': mysql, 'storage': storage, 'confirmed_by': actor_id,
        'confirmed_at': datetime.now(timezone.utc).isoformat()}
    infra['prometheus_binding'] = binding
    system.infra = encrypt_sensitive_fields(infra)
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
        event_type='prometheus.bound', target_type='system', target_id=system_id,
        output={'service': body['service'], 'storage_kind': storage.get('kind') if storage else None})
    session.commit()
    return binding


def status(session, system_id, org_id):
    system = require_system(session, system_id, org_id)
    infra = decrypt_sensitive_fields(system.infra or {})
    return {'discovery': infra.get('prometheus_discovery'), 'binding': infra.get('prometheus_binding')}


def read_mysql(session, system_id, org_id, metric='overview'):
    try:
        system, descriptor, service, command = setup(session, system_id, org_id)
        queries = bound_queries(descriptor)
    except (ValueError, LookupError) as exc:
        return {'status': 'binding_required', 'detail': str(exc), 'guidance': '请管理员先只读发现并确认MySQL和存储绑定'}
    if metric not in {'overview', 'connections', 'qps', 'uptime', 'storage', 'table_size', 'directory_size'}:
        return {'status': 'invalid_metric', 'detail': '不支持的指标分类'}
    result = {'status': 'ok', 'source': '目标系统Prometheus，按管理员绑定筛选',
        'binding': descriptor['infra']['prometheus_binding'], 'observed_at': datetime.now(timezone.utc).isoformat(), 'metrics': {}}
    requested = ['connections', 'qps', 'uptime', 'storage'] if metric == 'overview' else [metric]
    for key in requested:
        if key == 'directory_size':
            # Never relabel table/index estimates or host filesystem use as datadir size.
            result['metrics'][key] = {'status': 'not_collected', 'detail': '该口径尚无经过绑定的采集证据',
                'guidance': '表和索引大小需mysqld_exporter的info_schema.tables采集；实际数据目录占用需目录/卷采集及映射确认，两者不能互代'}
            continue
        names = ['storage_total', 'storage_available', 'storage_free'] if key == 'storage' else [key]
        values = {}
        for name in names:
            if name not in queries:
                values[name] = {'status': 'not_collected', 'guidance': '需对方配置windows_exporter logical_disk或node_exporter文件系统采集，并由管理员确认MySQL数据卷映射'}
                continue
            response = command('query_prometheus', {'service': service['name'], 'query': queries[name]})
            if not response.get('ok'):
                reason = str(response.get('result') or '未知错误')
                values[name] = {'status': 'collector_offline' if '离线' in reason or 'offline' in reason else 'query_failed', 'detail': reason}
                continue
            rows = response.get('result') or []
            if not rows:
                values[name] = {'status': 'no_matching_series', 'detail': '所绑定目标未返回该指标，不能当作0',
                    'guidance': '检查目标up和exporter是否启用此指标；rate还需要足够的历史样本'}
            elif key == 'table_size':
                values[name] = {'status': 'available', 'rows': rows[:50], 'has_more': bool(response.get('truncated') or len(rows) > 50),
                    'unit': 'bytes', 'basis': 'information_schema表/索引元数据估算，不等于数据目录实际占用；不含binlog等其他文件'}
            elif len(rows) != 1:
                values[name] = {'status': 'ambiguous_target', 'detail': '返回多个序列，请重新绑定，未计算合计'}
            else:
                value = rows[0].get('value', [])
                try:
                    import math
                    number = float(value[1])
                    if not math.isfinite(number):
                        raise ValueError('non-finite')
                    age = datetime.now(timezone.utc).timestamp() - float(value[0])
                    if age > 300 or age < -60:
                        values[name] = {'status': 'stale_sample' if age > 300 else 'clock_skew',
                            'detail': '样本超过5分钟或时钟明显超前，不能作为当前值', 'sample_time': value[0]}
                        continue
                    values[name] = {'status': 'available', 'value': number, 'sample_time': value[0],
                        'unit': 'bytes' if name.startswith('storage_') else 'seconds' if name == 'uptime' else 'queries/s' if name == 'qps' else 'connections',
                        'labels': rows[0].get('metric', {})}
                except (ValueError, TypeError, IndexError):
                    values[name] = {'status': 'query_failed', 'detail': '样本不是有效有限数值'}
        result['metrics'][key] = values
    if any(v.get('status') != 'available' for group in result['metrics'].values() for v in (group.values() if 'status' not in group else [group]) if isinstance(v, dict)):
        result['status'] = 'partial_or_unavailable'
    return result
