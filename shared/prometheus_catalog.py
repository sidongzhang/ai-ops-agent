"""Read-only metric discovery and constructed queries; never accepts raw PromQL/URLs."""
import json
import math
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar

import requests
from connectors.prometheus import (
    endpoint_identity,
    find_prometheus_service,
    prometheus_service_url,
    selector,
)

COMMAND = 'prometheus_catalog'
MAX_BODY = 2 * 1024 * 1024
MAX_NAMES = 5000
MAX_ROWS = 50
MAX_POINTS = 300
_CACHE = {}
_TRANSPORT = ContextVar('prometheus_catalog_transport', default=None)


@contextmanager
def using_transport(reader):
    token = _TRANSPORT.set(reader)
    try:
        yield
    finally:
        _TRANSPORT.reset(token)

_SECRET = re.compile(r'password|passwd|secret|token|credential|authorization', re.IGNORECASE)


def safe_labels(labels):
    return {str(k): str(v)[:256] for k, v in labels.items()
        if not _SECRET.search(str(k)) and not (':/' in str(v) and ('@' in str(v) or '?' in str(v)))}


def target_labels(value):
    if not isinstance(value, dict) or set(value) != {'job', 'instance'}:
        raise ValueError('目标须明确job和instance，不能使用正则或空范围')
    if any(not isinstance(v, str) or not v or len(v) > 256 for v in value.values()):
        raise ValueError('目标标签无效')
    if safe_labels(value) != value:
        raise ValueError('目标标签包含凭据，需先修正来源标签')
    selector(value)
    return dict(value)


def metric_scope(descriptor):
    scope = (descriptor.get('infra') or {}).get('prometheus_scope') or {}
    source = find_prometheus_service(descriptor) or {}
    direct = (scope.get('mode') == 'platform' and source.get('platform_revision')
              and scope.get('connection_revision') == source.get('platform_revision'))
    if scope.get('endpoint_identity') != endpoint_identity(descriptor) or not (scope.get('collector_id') or direct):
        raise ValueError('请管理员先确认本系统允许读取的指标目标；不会自动查询其他系统')
    targets = scope.get('targets')
    if not isinstance(targets, list) or not 1 <= len(targets) <= (50 if direct else 10):
        raise ValueError('已确认目标范围无效，请重新选择监控目标')
    return [target_labels(t) for t in targets]


def prepare(descriptor, args):
    """Same validation at platform dispatch and on the remote Collector."""
    action = args.get('action', 'targets')
    if action not in {'targets', 'search', 'read'}:
        raise ValueError('不支持的只读指标操作')
    service = find_prometheus_service(descriptor)
    if not service or args.get('service') not in (None, '', service['name']):
        raise ValueError('Prometheus服务不属于当前系统的唯一登记目标')
    allowed = {'action', 'service', 'search', 'offset', 'metric', 'target', 'labels', 'operation', 'window_seconds', 'start', 'end', 'step_seconds'}
    if set(args) - allowed:
        raise ValueError('不接受任意URL、PromQL或其他查询参数')
    result = {'action': action, 'service': service['name']}
    if action == 'targets':
        return result
    targets = metric_scope(descriptor)
    if action == 'search':
        query, offset = args.get('search', ''), args.get('offset', 0)
        if not isinstance(query, str) or len(query) > 100 or type(offset) is not int or not 0 <= offset <= MAX_NAMES:
            raise ValueError('指标目录关键词或分页无效')
        return {**result, 'search': query, 'offset': offset}
    metric = args.get('metric', '')
    if not isinstance(metric, str) or not re.fullmatch(r'[a-zA-Z_:][a-zA-Z0-9_:]{0,199}', metric):
        raise ValueError('只能选择精确指标名，不能输入表达式')
    target = args.get('target') or (targets[0] if len(targets) == 1 else None)
    target = target_labels(target)
    if target not in targets:
        raise ValueError('查询目标未被当前系统管理员确认')
    labels = args.get('labels') or {}
    if not isinstance(labels, dict) or len(labels) > 8 or any(
            not isinstance(k, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', k)
            or k == '__name__' or _SECRET.search(k) or not isinstance(v, str) or len(v) > 256
            for k, v in labels.items()):
        raise ValueError('额外标签无效，仅支持最多8个精确匹配条件')
    if any(key in target and target[key] != value for key, value in labels.items()):
        raise ValueError('不能覆盖已确认的job或instance')
    operation = args.get('operation', 'instant')
    if operation not in {'instant', 'rate', 'increase', 'range'}:
        raise ValueError('仅支持instant/rate/increase/range，不接受任意PromQL')
    result.update(metric=metric, target=target, labels=labels, operation=operation)
    if operation in {'rate', 'increase'}:
        window = args.get('window_seconds', 60)
        if type(window) is not int or not 30 <= window <= 3600:
            raise ValueError('速率窗口须为30～3600秒')
        result['window_seconds'] = window
    if operation == 'range':
        start, end, step = args.get('start'), args.get('end'), args.get('step_seconds', 60)
        if any(type(v) not in (int, float) or not math.isfinite(v) for v in (start, end)):
            raise ValueError('区间查询须明确UTC Unix秒起止时间')
        if type(step) is not int or not 15 <= step <= 3600 or not 0 < end - start <= 86400 or end > time.time() + 60:
            raise ValueError('区间最多24小时，步长15～3600秒，结束时间不能在未来')
        if (end - start) / step + 1 > MAX_POINTS:
            raise ValueError('每条序列最多300点，请增大step_seconds')
        result.update(start=start, end=end, step_seconds=step)
    return result


def _get(url, path, params=None):
    """Bound bytes before JSON parsing, including chunked responses."""
    transport = _TRANSPORT.get()
    if transport is not None:
        return transport(url, path, params)
    deadline = time.monotonic() + 12
    with requests.get(url + '/api/v1/' + path, params=params, timeout=(3, 7), allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            raise ValueError(f'Prometheus只读接口{path}返回HTTP{response.status_code}，未跟随重定向')
        raw = bytearray()
        for chunk in response.iter_content(65536):
            raw.extend(chunk)
            if len(raw) > MAX_BODY or time.monotonic() > deadline:
                raise ValueError('Prometheus响应超过2MiB，请缩小目标或标签；未返回截断内容')
        payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get('status') != 'success':
        raise ValueError('Prometheus查询未成功')
    warnings = payload.get('warnings') or []
    if not isinstance(warnings, list):
        raise ValueError('Prometheus警告字段格式无效')  # noqa: TRY004 - malformed remote value
    return payload.get('data'), [str(w)[:300] for w in warnings[:5]]


def _names(descriptor, url, start=None, end=None):
    targets = metric_scope(descriptor)
    scope = (descriptor.get('infra') or {}).get('prometheus_scope') or {}
    key = json.dumps([descriptor.get('id'), scope.get('collector_id'), scope.get('confirmed_at'), url, targets, start, end], sort_keys=True)
    cached = _CACHE.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1], cached[2]
    now = time.time()
    params = [('match[]', selector(t)) for t in targets] + [('start', now - 300 if start is None else start), ('end', now if end is None else end)]
    values, warnings = _get(url, 'label/__name__/values', params)
    if not isinstance(values, list) or any(not isinstance(name, str) for name in values):
        raise ValueError('指标目录响应格式无效')
    values = sorted({name for name in values if re.fullmatch(r'[a-zA-Z_:][a-zA-Z0-9_:]{0,199}', name)})
    if len(values) > MAX_NAMES:
        raise ValueError('指标目录超过5000项，请缩小目标范围，不返回伪装完整的目录')
    if len(_CACHE) >= 32:
        _CACHE.clear()
    _CACHE[key] = (time.monotonic() + 60, values, warnings)
    return values, warnings


def _metadata(url, name, target):
    try:
        data, warnings = _get(url, 'targets/metadata', {'metric': name, 'match_target': selector(target), 'limit': 2})
        entries = [x for x in data if isinstance(x, dict) and isinstance(x.get('target'), dict) and x['target'].get('job') == target['job'] and x['target'].get('instance') == target['instance']] if isinstance(data, list) else []
        unique = {(str(x.get('type', 'unknown')), str(x.get('help', ''))[:1000], str(x.get('unit') or '')[:100]) for x in entries}
        if len(unique) == 1:
            kind, help_text, unit = next(iter(unique))
            return {'type': kind, 'help': help_text, 'unit': unit or None, 'source': 'target_metadata'}, warnings
        return {'type': 'unknown', 'unit': None, 'help': '', 'source': 'unavailable_or_ambiguous'}, warnings
    except (ValueError, requests.RequestException):
        return {'type': 'unknown', 'unit': None, 'help': '', 'source': 'unavailable'}, ['目标元数据不可用；不按指标名称猜测单位或类型']


def execute(descriptor, args):
    args = prepare(descriptor, args)
    url = prometheus_service_url(find_prometheus_service(descriptor))
    if args['action'] == 'targets':
        data, warnings = _get(url, 'targets', {'state': 'active'})
        raw = data.get('activeTargets', []) if isinstance(data, dict) else []
        if not isinstance(raw, list):
            raise ValueError('抓取目标响应格式无效')
        targets = []
        for row in raw[:100]:
            if not isinstance(row, dict) or not isinstance(row.get('labels'), dict):
                raise ValueError('抓取目标标签格式无效')  # noqa: TRY004 - malformed remote value
            labels = row['labels']
            try:
                target = target_labels({k: labels.get(k) for k in ('job', 'instance')})
            except ValueError:
                warnings.append('有目标缺少可用job/instance或标签含凭据，不能选择')
                continue
            health = row.get('health') if row.get('health') in {'up', 'down', 'unknown'} else 'unknown'
            targets.append({'labels': target, 'health': health, 'last_scrape': str(row.get('lastScrape') or '')[:100]})
        return {'version': 2, 'status': 'targets_discovered', 'targets': targets, 'total_targets': len(raw),
            'truncated': len(raw) > 100, 'warnings': warnings, 'note': '抓取成功不代表业务健康；仅列目标，未自动扩大查询范围'}
    names, warnings = _names(descriptor, url, args.get('start'), args.get('end'))
    if args['action'] == 'search':
        query = args['search'].strip().lower()
        aliases = {'内存': ['memory', 'mem', 'ram'], '磁盘': ['disk', 'filesystem', 'volume', 'storage'],
            '处理器': ['cpu'], '连接': ['connection', 'threads_connected'], '运行时间': ['uptime', 'start_time']}
        terms = aliases.get(query, query.split())[:6]
        found = [n for n in names if not terms or any(term in n.lower() for term in terms)]
        offset = args['offset']
        return {'version': 2, 'status': 'catalog_available', 'metrics': found[offset:offset + 50],
            'total_matches': len(found), 'total_catalog': len(names), 'offset': offset,
            'next_offset': offset + 50 if offset + 50 < len(found) else None,
            'targets': metric_scope(descriptor), 'warnings': warnings,
            'note': '目录为最近5分钟范围的名称元数据，可能包含无当前样本的名称；调用read读取实际样本与说明，不猜单位'}
    if args['metric'] not in names:
        return {'version': 2, 'status': 'metric_not_found', 'metric': args['metric'], 'warnings': warnings,
            'detail': '所确认目标的目录未找到该指标，不能当成0，也不会查询其他目标'}
    metadata, more = _metadata(url, args['metric'], args['target'])
    warnings += more
    if args['operation'] in {'rate', 'increase'} and metadata['type'] != 'counter':
        raise ValueError('仅对来源明确声明为counter的指标计算rate/increase；未知类型不能猜算')
    expression = args['metric'] + selector({**args['target'], **args['labels']})
    if args['operation'] in {'rate', 'increase'}:
        expression = f"{args['operation']}({expression}[{args['window_seconds']}s])"
    params = {'query': expression, 'timeout': '5s', 'limit': 51, 'lookback_delta': '5m'}
    path = 'query'
    if args['operation'] == 'range':
        path = 'query_range'
        params.update(start=args['start'], end=args['end'], step=args['step_seconds'])
    data, more = _get(url, path, params)
    warnings += more
    expected = 'matrix' if path == 'query_range' else 'vector'
    if not isinstance(data, dict) or data.get('resultType') != expected or not isinstance(data.get('result'), list):
        raise ValueError('Prometheus样本结果类型无效，未作为数值返回')
    rows = []
    for item in data['result'][:MAX_ROWS]:
        if not isinstance(item, dict) or not isinstance(item.get('metric'), dict):
            raise ValueError('样本标签格式无效')  # noqa: TRY004 - malformed remote value
        labels = item.get('metric') or {}
        if labels.get('__name__') and labels['__name__'] != args['metric']:
            raise ValueError('返回指标名称与请求不符，拒绝使用')
        if any(str(labels.get(k, '')) != v for k, v in {**args['target'], **args['labels']}.items()):
            raise ValueError('返回样本不属于指定目标和标签，拒绝交叉使用')
        samples = item.get('values') if expected == 'matrix' else [item.get('value')]
        if not isinstance(samples, list) or not samples or len(samples) > MAX_POINTS:
            raise ValueError('样本数量或格式无效，请缩小查询')
        rendered = []
        for sample in samples:
            try:
                stamp, number = float(sample[0]), float(sample[1])
                if not math.isfinite(stamp) or not math.isfinite(number):
                    raise ValueError('non-finite')
            except (ValueError, TypeError, IndexError) as exc:
                raise ValueError('样本包含非有限值或无效时间，不能当作0') from exc
            if expected == 'matrix' and not args['start'] <= stamp <= args['end']:
                raise ValueError('返回样本超出请求时间范围')
            age = time.time() - stamp
            rendered.append({'timestamp': stamp, 'value': number,
                'status': 'historical' if expected == 'matrix' else 'clock_skew' if age < -60 else 'stale' if age > 300 else 'current'})
        rows.append({'labels': safe_labels(labels), 'samples': rendered})
    return {'version': 2, 'status': 'samples_available' if rows else 'no_current_samples',
        'metric': args['metric'], 'target': args['target'], 'metadata': metadata, 'operation': args['operation'],
        'query': expression, 'range': {k: args[k] for k in ('start', 'end', 'step_seconds') if k in args},
        'window_seconds': args.get('window_seconds'), 'rows': rows,
        'timestamp_basis': 'prometheus_evaluation_time_not_original_scrape_time',
        'result_unit': (metadata['unit'] + '/s' if args['operation'] == 'rate' else metadata['unit']) if metadata['unit'] else None,
        'has_more': len(data['result']) > MAX_ROWS or any('truncat' in w.lower() or 'limit' in w.lower() for w in warnings),
        'warnings': warnings, 'observed_at': time.time(),
        'note': '时间为Prometheus返回的求值时刻，不代表原始采集时刻；即时选择器lookback限定5分钟。单位未知时不猜测，部分序列不冒充全量，存储样本不自动等于MySQL数据目录占用'}
