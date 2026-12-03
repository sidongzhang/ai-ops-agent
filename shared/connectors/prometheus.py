"""
Prometheus 连接器：拉对方 Prometheus 的指标做探活（agentless）。
service.url 优先；否则回退 system.infra.prometheus.url。
service.up_query 指定探活用的 PromQL（默认 up），结果中任一序列值 >=1 视为正常。
"""
import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit

import requests

from .base import Connector


def prometheus_service_url(service: dict) -> str:
    """Resolve only a registered endpoint; preserve reverse-proxy path prefixes."""
    if service.get('enabled') is False:
        return ''
    config = service.get('config') or {}
    url = service.get('url') or config.get('url') or service.get('health_url') or config.get('health_url') or ''
    if not url:
        return ''
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return ''
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        return ''
    kind = service.get('connector') or ('http' if service.get('health_url') or config.get('health_url') else '')
    if kind != 'prometheus' and (kind != 'http' or not (
        port == 9090 or 'prometheus' in service.get('name', '').lower()
        or 'prometheus' in parsed.hostname.lower()
    )):
        return ''
    path = parsed.path.rstrip('/')
    for suffix in ('/-/ready', '/-/healthy'):
        if path.endswith(suffix):
            path = path[:-len(suffix)]
            break
    return urlunsplit((parsed.scheme, parsed.netloc, path, '', ''))


def find_prometheus_service(descriptor: dict) -> dict | None:
    services = [svc for svc in descriptor.get('services', []) if prometheus_service_url(svc)]
    explicit = [svc for svc in services if svc.get('connector') == 'prometheus']
    candidates = explicit or services
    if len(candidates) > 1:
        raise ValueError('存在多个 Prometheus 查询目标，请明确配置唯一的指标查询服务')
    return candidates[0] if candidates else None


def find_prometheus_url(descriptor: dict) -> str:
    service = find_prometheus_service(descriptor)
    if service:
        return prometheus_service_url(service)
    # Legacy platform-hosted configuration. Remote callers still require a
    # registered service name and must never use this URL for a direct request.
    infra = descriptor.get('infra') or {}
    url = infra.get('prometheus_url') or (infra.get('prometheus') or {}).get('url')
    return prometheus_service_url({'connector': 'prometheus', 'url': url}) if url else ''


def endpoint_identity(descriptor):
    service = find_prometheus_service(descriptor)
    if not service:
        raise ValueError('未登记Prometheus服务')
    identity = [service.get('name'), prometheus_service_url(service)]
    if service.get('platform_revision'):
        identity.append(service['platform_revision'])
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def mysql_service_identity(service):
    value = [service.get('name'), service.get('connector'), service.get('config') or {}]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def selector(labels):
    if not labels or not (labels.get('instance') or labels.get('target_id')):
        raise ValueError('必须明确绑定instance或target_id，不能查询所有实例')
    if any(not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', str(k)) or len(str(v)) > 256 for k, v in labels.items()):
        raise ValueError('指标标签格式或长度无效')
    return '{' + ','.join(f'{key}={json.dumps(str(value), ensure_ascii=False)}' for key, value in sorted(labels.items())) + '}'


def bound_queries(descriptor):
    binding = (descriptor.get('infra') or {}).get('prometheus_binding') or {}
    if not binding or binding.get('endpoint_identity') != endpoint_identity(descriptor):
        raise ValueError('尚未完成管理员指标绑定，或Prometheus地址已变化，请重新发现并确认')
    if binding.get('mysql_service_identity'):
        service = next((s for s in descriptor.get('services', []) if s.get('name') == binding.get('service')), None)
        if not service or service.get('enabled') is False or mysql_service_identity(service) != binding['mysql_service_identity']:
            raise ValueError('MySQL服务配置已变化或停用，请管理员重新确认指标绑定')
    labels = selector(binding.get('mysql_labels') or {})
    queries = {
        'connections': 'mysql_global_status_threads_connected' + labels,
        'qps': f'rate(mysql_global_status_queries{labels}[1m])',
        'uptime': 'mysql_global_status_uptime' + labels,
        'mysql_up': 'mysql_up' + labels,
        'table_size': 'mysql_info_schema_table_size' + labels,
    }
    storage = binding.get('storage') or {}
    if storage:
        disk = selector(storage.get('labels') or {})
        if storage.get('kind') == 'windows':
            queries.update(storage_total='windows_logical_disk_size_bytes' + disk,
                           storage_available='windows_logical_disk_free_bytes' + disk,
                           storage_free='windows_logical_disk_free_bytes' + disk)
        elif storage.get('kind') == 'filesystem':
            queries.update(storage_total='node_filesystem_size_bytes' + disk,
                           storage_available='node_filesystem_avail_bytes' + disk,
                           storage_free='node_filesystem_free_bytes' + disk)
    return queries


def bind_promql(descriptor, query):
    """A small fixed query set, not a regex-based arbitrary PromQL rewriter."""
    queries = bound_queries(descriptor)
    aliases = {'mysql_global_status_threads_connected': 'connections',
        'rate(mysql_global_status_queries[1m])': 'qps', 'mysql_global_status_uptime': 'uptime', 'mysql_up': 'mysql_up'}
    if query in queries.values():
        return query
    if query in aliases:
        return queries[aliases[query]]
    raise ValueError('该表达式不在已绑定的MySQL指标范围内，请使用query_mysql_metrics；禁止查询其他实例')


class PrometheusConnector(Connector):
    kind = 'prometheus'

    def _url(self):
        return (self.service.get('url')
                or ((self.system.get('infra', {}) or {}).get('prometheus', {}) or {}).get('url'))

    def health(self) -> tuple:
        url = self._url()
        if not url:
            return False, '未配置 Prometheus url'
        query = self.service.get('up_query') or 'up'
        try:
            r = requests.get(f'{url}/api/v1/query', params={'query': query}, timeout=5)
            if r.status_code != 200:
                return False, f'Prometheus HTTP {r.status_code}'
            payload = r.json()
            if payload.get('status') != 'success':
                return False, f"PromQL 无效：{payload.get('error', '查询失败')}"
            result = payload.get('data', {}).get('result', [])
            if not result:
                return False, f"指标校验失败：查询 '{query}' 无结果，请确认指标名和抓取目标"
            vals = []
            for item in result:
                try:
                    vals.append(float(item.get('value', [0, '0'])[1]))
                except (ValueError, TypeError):
                    pass
            if not vals:
                return False, f"指标校验失败：查询 '{query}' 未返回数值"
            ok = any(v >= 1 for v in vals)
            if not ok:
                return False, f"指标存在但当前值均小于 1：{query} => {vals[:5]}"
            return True, f"指标校验通过：{query} => {vals[:5]}"
        except Exception as e:  # noqa: BLE001 - connector boundary reports probe failures
            return False, str(e)
