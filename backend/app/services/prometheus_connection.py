"""Per-system Prometheus API connection; credentials stay on the platform."""
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.core.config import settings
from app.core.security import decrypt_sensitive_fields, encrypt_sensitive_fields
from app.services.audit import record_audit_event
from app.services.prometheus_http import ConnectionFailure, Transport, normalize_url, validate_ca
from app.services.systems.access import require_system

KEY = 'prometheus_connection'
SCOPED_KEYS = ('prometheus_scope', 'prometheus_catalog_discovery', 'prometheus_discovery',
               'prometheus_binding', 'prometheus_service_bindings', 'resource_mappings')

RECOMMENDED = [
    ('node_memory_MemAvailable_bytes', '主机可用内存'), ('node_memory_MemTotal_bytes', '主机总内存'),
    ('node_cpu_seconds_total', '主机CPU累计时间'), ('node_filesystem_avail_bytes', '磁盘可用空间'),
    ('node_filesystem_size_bytes', '磁盘总空间'), ('node_load1', '主机1分钟负载'),
    ('windows_memory_available_bytes', '主机可用内存'), ('windows_cs_physical_memory_bytes', '主机物理内存'),
    ('windows_cpu_time_total', '主机CPU累计时间'), ('windows_cpu_logical_processor', '逻辑处理器数'),
    ('windows_logical_disk_free_bytes', '磁盘剩余空间'), ('windows_logical_disk_size_bytes', '磁盘总空间'),
    ('mysql_up', 'MySQL连接状态'), ('mysql_global_status_threads_connected', 'MySQL当前连接数'),
    ('mysql_global_status_threads_running', 'MySQL运行线程数'), ('mysql_global_status_uptime', 'MySQL运行时间'),
    ('rabbitmq_queue_messages_ready', 'RabbitMQ待处理消息'), ('rabbitmq_queue_messages_unacked', 'RabbitMQ未确认消息'),
    ('rabbitmq_queue_messages', 'RabbitMQ队列消息'), ('rabbitmq_queue_consumers', 'RabbitMQ消费者数'),
    ('rabbitmq_connections', 'RabbitMQ连接数'), ('rabbitmq_channels', 'RabbitMQ通道数'),
    ('probe_success', '页面或接口探测结果'), ('probe_duration_seconds', '页面或接口探测耗时'),
    ('probe_http_status_code', '页面或接口HTTP状态码'),
    ('jvm_memory_used_bytes', 'Java已用内存'), ('jvm_threads_live_threads', 'Java活动线程'),
    ('process_uptime_seconds', '进程运行时间'), ('process_resident_memory_bytes', '进程驻留内存'),
    ('namedprocess_namegroup_num_procs', '匹配的进程数量'), ('namedprocess_namegroup_memory_bytes', '进程组内存'),
    ('container_memory_working_set_bytes', '容器工作集内存'), ('container_cpu_usage_seconds_total', '容器CPU累计时间'),
    ('redis_up', 'Redis连接状态'), ('redis_connected_clients', 'Redis客户端连接数'),
    ('redis_memory_used_bytes', 'Redis已用内存'),
    ('algp_resource_running', '资源运行状态'), ('algp_resource_healthy', '资源健康探测'),
    ('algp_resource_cpu_percent', '资源CPU占用观测'), ('algp_resource_memory_used_bytes', '资源已用内存'),
    ('algp_resource_memory_total_bytes', '资源内存总量'), ('algp_resource_disk_used_percent', '资源磁盘占用观测'),
    ('up', 'Prometheus采集状态'),
]


class ConnectionIn(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    base_url: str = Field(min_length=1, max_length=1024)
    auth_type: Literal['none', 'basic', 'bearer'] = 'none'
    username: str = Field(default='', max_length=256)
    password: SecretStr | None = None
    token: SecretStr | None = None
    ca_pem: str = Field(default='', max_length=65536)


def is_platform(system):
    infra = getattr(system, 'infra', None) or {}
    return infra.get('prometheus_mode') == 'platform' or (infra.get(KEY) or {}).get('mode') == 'platform'


def config_for(system, *, tested=False):
    raw = (system.infra or {}).get(KEY) or {}
    if raw.get('mode') != 'platform':
        raise ValueError('请先在数据连接中填写 Prometheus 地址并测试连接')
    try:
        config = decrypt_sensitive_fields(raw)
    except Exception:
        raise ValueError('无法解密监控连接，请联系平台管理员检查凭据配置') from None
    last = config.get('last_test') or {}
    if tested and not (last.get('ok') and last.get('revision') == config.get('revision')):
        raise ValueError('请先测试当前 Prometheus 连接，通过后再接入监控目标')
    return config


def descriptor_for(system, services):
    from app.services.descriptors.builder import system_to_descriptor
    from connectors.prometheus import prometheus_service_url
    descriptor = system_to_descriptor(system, services)
    if not is_platform(system):
        return descriptor
    config = config_for(system)
    descriptor['services'] = [s for s in descriptor['services']
                              if s.get('connector') != 'prometheus' and not prometheus_service_url(s)]
    descriptor['services'].append({'name': 'Prometheus API', 'connector': 'prometheus',
                                   'url': config['base_url'], 'platform_revision': config['revision']})
    return descriptor


def _descriptor(session, system):
    from app.repositories.systems import list_enabled_services_for_system
    return descriptor_for(system, list_enabled_services_for_system(session, system.id))


def _clear_scope(infra):
    return {k: v for k, v in infra.items() if k not in SCOPED_KEYS}


def status(session, system_id, org_id):
    system = require_system(session, system_id, org_id)
    if not (system.infra or {}).get(KEY):
        return {'configured': False, 'tested': False, 'ready': False, 'mode': 'platform'}
    config = config_for(system)
    last = config.get('last_test') or {}
    tested = bool(last.get('ok') and last.get('revision') == config.get('revision'))
    from prometheus_catalog import endpoint_identity
    scope = (system.infra or {}).get('prometheus_scope') or {}
    endpoint = endpoint_identity(_descriptor(session, system))
    discovery = (system.infra or {}).get('prometheus_catalog_discovery') or {}
    ready = tested and scope.get('mode') == 'platform' and scope.get('endpoint_identity') == endpoint
    return {'configured': True, 'mode': 'platform', 'base_url': config['base_url'],
            'auth_type': config['auth_type'], 'username': config.get('username', ''),
            'has_password': bool(config.get('password')), 'has_token': bool(config.get('token')),
            'ca_pem': config.get('ca_pem', ''), 'revision': config['revision'],
            'tested': tested, 'ready': bool(ready), 'last_test': last,
            'targets': discovery.get('targets', []) if discovery.get('endpoint_identity') == endpoint else [],
            'total_targets': discovery.get('total_targets', 0), 'truncated': bool(discovery.get('truncated')),
            'warnings': discovery.get('warnings', []), 'selected_targets': scope.get('targets', []) if ready else []}


def configure(session, system_id, org_id, body, actor_id):
    system = require_system(session, system_id, org_id)
    url = normalize_url(body.base_url)
    validate_ca(body.ca_pem)
    if not settings.encryption_key:
        raise ValueError('平台尚未配置凭据加密，不能保存监控连接，请联系平台管理员')
    session.refresh(system, with_for_update=True)
    old = config_for(system) if (system.infra or {}).get(KEY) else {}
    retain = (old.get('base_url'), old.get('auth_type'), old.get('username', '')) == (url, body.auth_type, body.username.strip())
    values = body.model_dump(exclude={'password', 'token'})
    values.update(base_url=url, username=body.username.strip())
    for field in ('password', 'token'):
        incoming = getattr(body, field)
        value = incoming.get_secret_value() if incoming is not None else old.get(field, '') if retain else ''
        if len(value) > 8192 or '\r' in value or '\n' in value:
            raise ValueError('认证信息过长或包含换行，请重新填写')
        values[field] = value
    if ':' in values['username'] or any(ord(c) < 32 for c in values['username']):
        raise ValueError('用户名不能包含冒号或控制字符')
    if values['token'].lower().startswith('bearer '):
        values['token'] = values['token'][7:].strip()
    if body.auth_type == 'bearer' and any(ord(c) < 33 or ord(c) > 126 for c in values['token']):
        raise ValueError('Token不能包含空格、换行或非ASCII字符，请重新复制')
    if body.auth_type == 'basic' and (not values['username'] or not values['password']):
        raise ValueError('请填写用户名和密码；更换地址或用户名后需要重新填写密码')
    if body.auth_type == 'bearer' and not values['token']:
        raise ValueError('请填写访问 Token；更换地址后需要重新填写')
    if body.auth_type != 'basic':
        values['password'] = ''
        values['username'] = ''
    if body.auth_type != 'bearer':
        values['token'] = ''
    values.update(mode='platform', revision=uuid4().hex, last_test=None)
    system.infra = {**_clear_scope(system.infra or {}), KEY: encrypt_sensitive_fields(values),
                    'prometheus_mode': 'platform'}
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
                       event_type='prometheus_connection.configured', target_type='system', target_id=system_id,
                       output={'mode': 'platform', 'auth_type': body.auth_type})
    session.commit()
    return status(session, system_id, org_id)


def _fresh(session, system, revision):
    session.refresh(system, with_for_update=True)
    current = config_for(system)
    if current['revision'] != revision:
        raise ValueError('连接配置已修改，本次旧配置的结果已丢弃，请重新测试')
    return current


def test_connection(session, system_id, org_id, actor_id):
    system = require_system(session, system_id, org_id)
    config = config_for(system)
    descriptor = _descriptor(session, system)
    from prometheus_catalog import execute, endpoint_identity, using_transport
    found = None
    try:
        with Transport(config) as transport, using_transport(transport.get):
            found = execute(descriptor, {'action': 'targets'})
            probe, _ = transport.get(config['base_url'], 'query', {'query': 'vector(1)', 'timeout': '5s'})
            if not isinstance(probe, dict) or probe.get('resultType') != 'vector' or not probe.get('result'):
                raise ConnectionFailure('not_prometheus', '接口没有返回有效的查询结果，请确认提供的是 Prometheus 查询接口')
        result = {'ok': True, 'detail': '连接成功，已验证监控查询接口', 'code': 'connected',
                  'target_count': len(found['targets'])}
    except (ConnectionFailure, ValueError) as exc:
        result = {'ok': False, 'detail': str(exc), 'code': getattr(exc, 'code', 'invalid_response')}
    current = _fresh(session, system, config['revision'])
    current['last_test'] = {**result, 'revision': current['revision'], 'tested_at': datetime.now(timezone.utc).isoformat()}
    infra = dict(system.infra or {})
    infra[KEY] = encrypt_sensitive_fields(current)
    if result['ok']:
        infra['prometheus_catalog_discovery'] = {**found, 'mode': 'platform', 'collector_id': None,
            'connection_revision': current['revision'], 'endpoint_identity': endpoint_identity(descriptor),
            'discovered_at': datetime.now(timezone.utc).isoformat()}
        old_scope = infra.get('prometheus_scope') or {}
        if any(t not in [row['labels'] for row in found['targets']] for t in old_scope.get('targets', [])):
            for key in ('prometheus_scope', 'prometheus_service_bindings', 'resource_mappings'):
                infra.pop(key, None)
    system.infra = infra
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
                       event_type='prometheus_connection.tested', target_type='system', target_id=system_id,
                       status='success' if result['ok'] else 'failed', output=result)
    session.commit()
    return {**result, **status(session, system_id, org_id)}


def confirm(session, system_id, org_id, targets, actor_id):
    from prometheus_catalog import endpoint_identity, target_labels
    system = require_system(session, system_id, org_id)
    config = config_for(system, tested=True)
    session.refresh(system, with_for_update=True)
    if config_for(system)['revision'] != config['revision']:
        raise ValueError('配置已修改，请重新测试')
    descriptor = _descriptor(session, system)
    infra = dict(system.infra or {})
    found = infra.get('prometheus_catalog_discovery') or {}
    if found.get('endpoint_identity') != endpoint_identity(descriptor) or not found.get('discovered_at'):
        raise ValueError('请先测试连接并发现当前监控目标')
    if (datetime.now(timezone.utc) - datetime.fromisoformat(found['discovered_at'])).total_seconds() > 1800:
        raise ValueError('发现结果已超过30分钟，请重新测试连接')
    if not isinstance(targets, list) or not 1 <= len(targets) <= 50:
        raise ValueError('请选择1～50个属于该系统的监控目标')
    targets = [target_labels(t) for t in targets]
    available = [t['labels'] for t in found.get('targets', [])]
    if any(t not in available for t in targets) or len({tuple(sorted(t.items())) for t in targets}) != len(targets):
        raise ValueError('只能选择本次实际发现的目标，且不能重复')
    scope = {'mode': 'platform', 'collector_id': None, 'connection_revision': config['revision'],
             'endpoint_identity': found['endpoint_identity'], 'targets': targets,
             'confirmed_by': actor_id, 'confirmed_at': datetime.now(timezone.utc).isoformat()}
    for key in ('prometheus_binding', 'prometheus_service_bindings', 'resource_mappings'):
        infra.pop(key, None)
    infra['prometheus_scope'] = scope
    system.infra = infra
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
                       event_type='prometheus_connection.connected', target_type='system', target_id=system_id,
                       output={'mode': 'platform', 'targets': targets})
    session.commit()
    return status(session, system_id, org_id)


def remove(session, system_id, org_id, actor_id):
    system = require_system(session, system_id, org_id)
    session.refresh(system, with_for_update=True)
    infra = _clear_scope(system.infra or {})
    infra.pop(KEY, None)
    infra['prometheus_mode'] = 'platform'  # Disconnect never silently reactivates an old collector source.
    system.infra = infra
    session.add(system)
    record_audit_event(session, org_id=org_id, system_id=system_id, actor_type='user', actor_id=actor_id,
                       event_type='prometheus_connection.disconnected', target_type='system', target_id=system_id)
    session.commit()
    return status(session, system_id, org_id)


def command_for(session, system, descriptor):
    config = config_for(system, tested=True)
    scope = (system.infra or {}).get('prometheus_scope')

    def command(name, args):
        if name != 'prometheus_catalog':
            return {'ok': False, 'result': '接口直连请使用监控指标查询；不经采集器执行远程操作'}
        try:
            from prometheus_catalog import execute, using_transport
            with Transport(config) as transport, using_transport(transport.get):
                result = execute(descriptor, args)
            session.refresh(system)
            fresh = config_for(system)
            if fresh['revision'] != config['revision'] or (system.infra or {}).get('prometheus_scope') != scope:
                return {'ok': False, 'result': '连接或监控目标已修改，旧结果未采用，请刷新后重试', 'code': 'configuration_changed'}
            config_for(system, tested=True)
            return {'ok': True, 'result': result, 'mode': 'platform', 'collector_id': None}
        except (ConnectionFailure, ValueError) as exc:
            return {'ok': False, 'result': str(exc), 'mode': 'platform',
                    'code': getattr(exc, 'code', 'query_failed'), 'collector_id': None}
    return command


def available_metrics(session, system_id, org_id, job, instance):
    from copy import deepcopy
    from prometheus_catalog import _names, metric_scope, target_labels, using_transport
    system = require_system(session, system_id, org_id)
    config = config_for(system, tested=True)
    descriptor = _descriptor(session, system)
    target = target_labels({'job': job, 'instance': instance})
    if target not in metric_scope(descriptor):
        raise ValueError('该监控对象未接入当前系统')
    scope = deepcopy((system.infra or {}).get('prometheus_scope'))
    descriptor['infra']['prometheus_scope']['targets'] = [target]
    with Transport(config) as transport, using_transport(transport.get):
        names, warnings = _names(descriptor, config['base_url'])
    session.refresh(system)
    if config_for(system, tested=True)['revision'] != config['revision'] or (system.infra or {}).get('prometheus_scope') != scope:
        raise ValueError('连接或监控目标已变化，请刷新后重试')
    return {'target': target, 'metrics': [{'metric': name, 'label': label} for name, label in RECOMMENDED if name in names],
            'total_metrics': len(names), 'warnings': warnings}
