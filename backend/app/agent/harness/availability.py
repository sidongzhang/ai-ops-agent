"""Data-source capabilities shared by model schemas and execution authorization."""
from app.core.config import settings

LEGACY_COLLECTOR_TOOLS = frozenset({
    'list_services', 'check_service', 'check_container_state', 'read_logs', 'search_logs',
    'query_prometheus', 'query_resource_overview', 'query_mysql_metrics',
    'run_redis_command', 'run_kafka_command', 'list_archive_files', 'read_archive_file',
    'fetch_archive_file', 'analyze_root_cause',
})


def direct_sources(deps):
    infra = (getattr(deps, 'descriptor', {}) or {}).get('infra') or {}
    return (not settings.collector_enabled or infra.get('collector_enabled') is False
            or infra.get('prometheus_mode') == 'platform')


def unavailable_reason(deps, name):
    direct = direct_sources(deps)
    if direct and name in LEGACY_COLLECTOR_TOOLS:
        return '此运行使用平台直连数据源；旧采集器、逐服务探测和执行工具未启用，请使用已接入的指标或数据库工具'
    if not direct:
        return ''
    providers = {'query_business_mysql': 'business_mysql_query',
                 'query_prometheus_metrics': 'prometheus_metrics_query',
                 'query_mysql_metrics': 'mysql_metrics_query',
                 'query_resource_overview': 'resource_query'}
    if name in providers and not getattr(deps, providers[name], None):
        return '当前运行未提供这项数据源能力；请使用工具目录中实际可用的来源'
    return ''


def available_names(deps):
    from .catalog import tool_catalog
    allowed = getattr(deps, 'allowed_tools', None)
    return frozenset(spec.name for spec in tool_catalog()
                     if (allowed is None or spec.name in allowed)
                     and not unavailable_reason(deps, spec.name))
