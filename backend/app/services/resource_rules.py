"""Versioned identification rules, never inferred units or execution authority."""
import hashlib
import json

VERSION = 'algp-resource-labels.v1'
METRICS = {
    'cpu': ['algp_resource_cpu_percent', 'algp_resource_cpu_count'],
    'memory': ['algp_resource_memory_used_bytes', 'algp_resource_memory_total_bytes'],
    'disk': ['algp_resource_disk_used_percent'],
    'status': ['algp_resource_collection_ok', 'algp_resource_running', 'algp_resource_healthy'],
}
ALL_METRICS = list(dict.fromkeys(n for names in METRICS.values() for n in names))
ALIASES = {
    'local-resource-backend': ['ALGP 后端', 'backend'],
    'local-resource-worker': ['HXMT Worker', 'worker'],
    'local-resource-frontend': ['SVOM 前端', 'frontend'],
    'local-resource-mysql': ['MySQL'],
    'local-resource-redis': ['Redis'],
    'local-resource-mq': ['RabbitMQ'],
}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def resource_key(target, target_id):
    return digest([target, target_id])[:24]


def normalized(value):
    return ''.join(str(value).casefold().split())


def identify(ctx, target, target_id):
    key = resource_key(target, target_id)
    record = ctx['mappings'].get(key) or {}
    services = ctx['services']
    if record.get('source_identity') == ctx['source_identity']:
        selected = next((s for s in services if s['id'] == record.get('service_id') and s['identity'] == record.get('service_identity')), None)
        if selected:
            return {'key': key, 'target_id': target_id, 'target': target, 'name': selected['name'], 'service_id': selected['id'],
                'mapping_status': 'confirmed', 'basis': record['basis'], 'candidates': []}
    if target_id == 'local-resource-host' and target['job'] == 'algp-local-resources':
        return {'key': key, 'target_id': target_id, 'target': target, 'name': '主机资源', 'service_id': None,
            'mapping_status': 'host', 'basis': VERSION + ': exporter明确的主机target_id；不代表MySQL数据目录', 'candidates': []}
    aliases = ALIASES.get(target_id, []) if target['job'] == 'algp-local-resources' else []
    candidates = [s for s in services if normalized(s['name']) in {normalized(a) for a in aliases}]
    selected = candidates[0] if len(candidates) == 1 else None
    return {'key': key, 'target_id': target_id, 'target': target, 'name': selected['name'] if selected else target_id,
        'service_id': selected['id'] if selected else None,
        'mapping_status': 'matched' if selected else 'ambiguous' if candidates else 'unmapped',
        'basis': VERSION + ': target_id约定与已登记服务名称唯一精确匹配' if selected else '不能可靠对应已登记服务，请owner确认',
        'candidates': [{'id': s['id'], 'name': s['name']} for s in candidates]}


def render(results, ctx):
    resources = {}
    checks = []
    for entry in results:
        result, metric, target = entry['result'], entry['metric'], entry['target']
        checks.append({'metric': metric, 'target': target, 'status': result.get('status'), 'detail': result.get('detail'),
            'cached': entry.get('cached', False), 'read_at': entry['read_at'], 'partial': result.get('has_more', False)})
        for row in result.get('rows', []):
            target_id = row.get('labels', {}).get('target_id')
            if not target_id:
                continue
            key = resource_key(target, target_id)
            item = resources.setdefault(key, {**identify(ctx, target, target_id), 'observations': []})
            meta = result.get('metadata') or {}
            trusted_meta = meta.get('source') == 'target_metadata'
            source_status = (row.get('samples') or [{}])[-1].get('status')
            item['observations'].append({'metric': metric, 'labels': row['labels'], 'samples': row.get('samples', []),
                'unit': result.get('result_unit') if trusted_meta else None, 'help': meta.get('help', ''),
                'type': meta.get('type', 'unknown'), 'status': 'stale' if source_status == 'stale' else 'clock_skew' if source_status == 'clock_skew' else 'available',
                'semantics': 'source_declared' if trusted_meta and (meta.get('help') or meta.get('unit')) else 'unconfirmed',
                'read_at': entry['read_at'], 'cached': entry.get('cached', False), 'partial': result.get('has_more', False),
                'timestamp_basis': result.get('timestamp_basis', 'prometheus_evaluation_time'),
                'note': '数值和标签为来源观测；缺失HELP/TYPE/UNIT时仅保留原值，不按名称猜单位。容器与整机CPU口径不可互代；无服务内存限额不算占比。'})
    return list(resources.values()), checks
